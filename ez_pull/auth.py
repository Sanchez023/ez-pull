from __future__ import annotations

import hashlib
import hmac
import re
import time
import urllib.parse
import uuid
from typing import Any, Optional

from .constants import DEFAULT_TOKEN, NODE_API_VERSION, SIGNATURE_WINDOW_SECONDS
from .util import json_bytes

HEADER_PREFIX = "X-EzPull"


def _header_value(headers, name: str, default: str = "") -> str:
    return headers.get(f"{HEADER_PREFIX}-{name}", default)


def _token_matches(provided: str, expected: Optional[str]) -> bool:
    """Constant-time token comparison that never matches an empty token."""
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), str(expected).encode("utf-8"))


# Endpoints that a relay-scoped token is allowed to call. Everything else on
# the management API requires the server admin token, so a compromised relay
# cannot use its own credential to read or change fleet-wide state.
RELAY_SERVICE_PATHS = frozenset({
    "/api/v1/capabilities",
    "/api/v1/desired",
    "/api/v1/register/edge",
})
RELAY_SCOPED_SUFFIXES = frozenset({"commands", "desired", "heartbeat", "telemetry/batch"})


class AuthMixin:
    token = DEFAULT_TOKEN

    def _relay_path_allowed(self, path: str, node_id: str) -> bool:
        """Return True when a relay-scoped token may call this path."""
        if path in RELAY_SERVICE_PATHS:
            return True
        if path == "/download" or path.startswith("/download/"):
            return True
        parts = path.split("/")
        if len(parts) >= 5 and parts[1:4] == ["api", "v1", "relays"]:
            if urllib.parse.unquote(parts[4]) == node_id:
                return "/".join(parts[5:]) in RELAY_SCOPED_SUFFIXES
            return False
        if path.startswith("/api/v1/sources/") and path.endswith("/relay"):
            return True
        if path.startswith("/api/v1/commands/") and path.endswith("/ack"):
            return True
        return False

    def _deny(self) -> bool:
        self._auth_cache = False
        self._auth_kind = ""
        self._auth_node_id = ""
        return False

    def setup(self) -> None:
        super().setup()
        self.request_id = str(uuid.uuid4())
        self.request_started_at = time.monotonic()

    def finish(self) -> None:
        try:
            self.log_message("request_id=%s status=%s duration_ms=%d", self.request_id, getattr(self, "_response_status", "-"), int((time.monotonic() - self.request_started_at) * 1000))
        finally:
            super().finish()

    def authorized(self) -> bool:
        self.request_id = _header_value(self.headers, "Request-Id") or getattr(self, "request_id", str(uuid.uuid4()))
        if hasattr(self, "_auth_cache"):
            return bool(self._auth_cache)
        auth = self.headers.get("Authorization", "")
        provided_token = auth[7:] if auth.startswith("Bearer ") else ""
        node_id = _header_value(self.headers, "Node")
        protocol = _header_value(self.headers, "Protocol")
        path_for_auth = self.path.split("?", 1)[0]
        register_token = getattr(self.server, "register_token", "") or ""
        if path_for_auth == "/api/v1/register/relay":
            # Relay enrollment only accepts the dedicated registration token.
            # The admin token is also accepted so operators can rotate a
            # relay's token, but a relay token itself can never re-register.
            if _token_matches(provided_token, self.server.auth_token):
                signing_token = self.server.auth_token
                auth_kind = "admin"
            elif _token_matches(provided_token, register_token):
                signing_token = register_token
                auth_kind = "register"
            else:
                return self._deny()
        elif protocol == "2" and node_id and self.server.store.is_known_relay(node_id):
            if self.server.store.verify_relay_token(node_id, provided_token):
                signing_token = provided_token
                auth_kind = "relay"
            else:
                return self._deny()
        elif _token_matches(provided_token, self.server.auth_token):
            signing_token = self.server.auth_token
            auth_kind = "admin"
        else:
            return self._deny()
        if auth_kind == "relay" and not self._relay_path_allowed(path_for_auth, node_id):
            return self._deny()
        self._auth_kind = auth_kind
        self._auth_node_id = node_id
        timestamp = _header_value(self.headers, "Timestamp")
        signature = _header_value(self.headers, "Signature")
        request_id = _header_value(self.headers, "Request-Id")
        body_hash = _header_value(self.headers, "Body-SHA256")
        if not timestamp or not signature:
            self._auth_cache = True
            return True
        try:
            timestamp_value = int(timestamp)
        except ValueError:
            return self._deny()
        if abs(int(time.time()) - timestamp_value) > SIGNATURE_WINDOW_SECONDS:
            return self._deny()
        if protocol == "2":
            if not request_id or not body_hash or not re.fullmatch(r"[0-9a-f]{64}", body_hash):
                return self._deny()
            actual_hash = hashlib.sha256(getattr(self, "_body_bytes", b"")).hexdigest()
            if not hmac.compare_digest(actual_hash, body_hash):
                return self._deny()
            canonical = f"v2\n{timestamp}\n{self.command.upper()}\n{self.path.split('?', 1)[0]}\n{node_id}\n{request_id}\n{body_hash}".encode()
        else:
            canonical = f"{timestamp}\n{self.command.upper()}\n{self.path.split('?', 1)[0]}\n{node_id}".encode()
        expected = hmac.new(signing_token.encode(), canonical, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return self._deny()
        if protocol == "2" and request_id:
            if not self.server.store.consume_request_id(request_id, node_id or "unknown"):
                return self._deny()
        # Signed service-to-service requests must identify a registered relay
        # when they operate on a relay-scoped API. Registration is the one
        # exception because it creates the relay record.
        path = self.path.split("?", 1)[0]
        if node_id and path.startswith("/api/v1/relays/"):
            relay_id = path.split("/")[4] if len(path.split("/")) > 4 else ""
            if relay_id and relay_id != node_id:
                return self._deny()
            if relay_id and not self.server.store.is_known_relay(relay_id):
                return self._deny()
        self._auth_cache = True
        return True

    def current_user(self) -> Optional[dict]:
        if self.authorized():
            if getattr(self, "_auth_kind", "admin") == "relay":
                return {"username": f"relay:{getattr(self, '_auth_node_id', '')}", "role": "relay"}
            return {"username": "system", "role": "admin"}
        return None

    def require_auth(self) -> bool:
        if self.authorized():
            return True
        self.send_auth_error()
        return False

    def send_auth_error(self) -> None:
        self.send_json(401, {"code": "AUTH_REQUIRED", "message": "需要有效身份凭据"})

    def require_token(self) -> bool:
        auth = self.headers.get("Authorization", "")
        provided = auth[7:] if auth.startswith("Bearer ") else ""
        if _token_matches(provided, getattr(self.server, "auth_token", "")):
            return True
        self.send_json(401, {"error": "invalid token"})
        return False

    def download_authorized(self) -> bool:
        """Allow service tokens unless public downloads are enabled."""
        if getattr(self.server, "download_auth", "token") == "none":
            return True
        return self.authorized()

    def send_json(self, status: int, value: Any) -> None:
        metrics = getattr(self.server, "metrics", None)
        if metrics is not None:
            metrics[f"http_responses_total{{status=\"{status}\"}}"] += 1
        body = json_bytes(value)
        self.send_response(status)
        self._response_status = status
        self.send_header("X-EzPull-Request-Id", getattr(self, "request_id", ""))
        self.send_header("X-EzPull-Node-API", NODE_API_VERSION)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body(self) -> bytes:
        if hasattr(self, "_body_bytes"):
            return self._body_bytes
        length = int(self.headers.get("Content-Length", "0"))
        if length > 8 * 1024 * 1024:
            raise ValueError("request too large")
        self._body_bytes = self.rfile.read(length)
        return self._body_bytes
