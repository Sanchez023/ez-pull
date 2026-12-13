from __future__ import annotations

import base64
import hashlib
import http.server
import json
import mimetypes
import os
import posixpath
import re
import shutil
import tarfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections import defaultdict, deque
from email.utils import formatdate
from pathlib import Path
from typing import Any, Optional

from .auth import AuthMixin, _header_value
from .constants import (
    DEFAULT_PAGE_SIZE,
    DEFAULT_RELAY_BATCH_CONCURRENCY,
    DEFAULT_TOKEN,
    LOG,
    MAX_PAGE_SIZE,
    MAX_TELEMETRY_BATCH_BYTES,
    MAX_TELEMETRY_EVENTS,
    NODE_API_VERSION,
    NODE_PROTOCOL_VERSION,
)
from .package_io import (
    PackageUploadError,
    detect_package_arch,
    package_upload_error_from_validation,
    parse_package_upload,
    validate_package_archive,
)
from .package_storage import LocalPackageStorage
from .security import unprotect_secret
from .util import json_bytes, now_ms, read_json, safe_package_component

class ServerHandler(AuthMixin, http.server.BaseHTTPRequestHandler):
    server_version = "EzPullServer/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("server %s - %s", self.address_string(), fmt % args)

    def _page(self) -> tuple[int, Optional[int], Optional[int]]:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        try:
            limit = max(1, min(int((query.get("limit") or [DEFAULT_PAGE_SIZE])[0]), MAX_PAGE_SIZE))
        except ValueError:
            limit = DEFAULT_PAGE_SIZE
        def number(name: str) -> Optional[int]:
            try:
                value = (query.get(name) or [None])[0]
                return int(value) if value is not None else None
            except (TypeError, ValueError):
                return None
        return limit, number("created_before") or number("cursor"), number("created_after")

    def _ready(self) -> tuple[bool, dict]:
        try:
            check = self.server.store.health_check()
            root = Path(getattr(self.server, "download_root", "/var/lib/ez-pull/files"))
            storage = getattr(self.server, "package_storage", None) or LocalPackageStorage(str(root))
            storage_ok, storage_label = storage.health()
            ready = check == "ok" and storage_ok
            if getattr(self.server, "auth_token", DEFAULT_TOKEN) == DEFAULT_TOKEN or getattr(self.server, "secret_key", "") in {"", "change-this-secret", "replace-with-a-long-random-key"}:
                ready = False
            return ready, {"ready": ready, "database": check, "download_root": storage_label}
        except Exception as exc:
            return False, {"ready": False, "error": str(exc)}

    def _desired_response(self, relay_id: str = "") -> dict:
        # 未携带中继身份的请求无法匹配工厂分组，按“未分配”处理。
        desired = self.server.store.desired_for_relay(relay_id) if relay_id else []
        return {"desired": desired, "protocol_version": NODE_PROTOCOL_VERSION}

    def _acquire_relay_slot(self, relay_id: str) -> Optional[threading.Semaphore]:
        limiters = getattr(self.server, "relay_batch_limiters", None)
        if limiters is None:
            limiters = {}
            self.server.relay_batch_limiters = limiters
        lock = getattr(self.server, "relay_batch_limiters_lock", None)
        if lock is None:
            lock = threading.Lock()
            self.server.relay_batch_limiters_lock = lock
        with lock:
            rate_state = getattr(self.server, "relay_batch_times", None)
            if rate_state is None:
                rate_state = defaultdict(deque)
                self.server.relay_batch_times = rate_state
            now = time.time()
            recent = rate_state[relay_id]
            while recent and now - recent[0] > 60:
                recent.popleft()
            if len(recent) >= getattr(self.server, "relay_batch_rate", 120):
                return None
            limiter = limiters.setdefault(relay_id, threading.Semaphore(getattr(self.server, "relay_batch_concurrency", DEFAULT_RELAY_BATCH_CONCURRENCY)))
            if not limiter.acquire(blocking=False):
                return None
            recent.append(now)
            return limiter

    def do_HEAD(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path == "/download" or path.startswith("/download/"):
            self.serve_download(head_only=True)
            return
        if path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def do_GET(self) -> None:
        if self.path == "/healthz":
            try:
                self.server.store.health_check()
                self.send_json(200, {"ok": True, "role": "server"})
            except Exception:
                self.send_json(503, {"ok": False, "role": "server"})
            return
        if self.path == "/readyz":
            ready, payload = self._ready()
            self.send_json(200 if ready else 503, payload)
            return
        if self.path == "/metrics":
            if not getattr(self.server, "metrics_public", False) and not self.require_auth():
                return
            metrics = getattr(self.server, "metrics", {})
            lines = [f"ez_pull_{key} {value}" for key, value in sorted(metrics.items())]
            try:
                if getattr(self.server.store, "backend", "sqlite") == "sqlite":
                    db_path = Path(self.server.store.path)
                    lines.append(f"ez_pull_sqlite_bytes {db_path.stat().st_size if db_path.exists() else 0}")
                    wal_path = Path(str(db_path) + "-wal")
                    lines.append(f"ez_pull_sqlite_wal_bytes {wal_path.stat().st_size if wal_path.exists() else 0}")
                for metric_name, table in (("deployment_events_pending", "ez_pull_deployment_events"), ("relays_total", "ez_pull_relays"), ("edges_total", "ez_pull_edges")):
                    count = self.server.store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    lines.append(f"ez_pull_{metric_name} {count}")
            except Exception:
                pass
            body = ("\n".join(lines) + "\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if urllib.parse.urlsplit(self.path).path == "/download" or urllib.parse.urlsplit(self.path).path.startswith("/download/"):
            self.serve_download(head_only=False)
            return
        if not self.require_auth():
            return
        path = self.path.split("?", 1)[0]
        service_only = (
            path == "/api/v1/desired"
            or (path.startswith("/api/v1/relays/") and path.endswith("/desired"))
            or (path.startswith("/api/v1/sources/") and path.endswith("/relay"))
        )
        if service_only and not self.authorized():
            self.send_json(401, {"error": "service authentication required"})
            return
        if path == "/api/v1/capabilities":
            self.send_json(200, {
                "node_api_version": NODE_API_VERSION,
                "node_protocol_version": NODE_PROTOCOL_VERSION,
            })
        elif path.startswith("/api/v1/relays/") and path.endswith("/desired"):
            relay_id = path.split("/")[4]
            if not self.server.store.is_known_relay(relay_id):
                self.send_json(404, {"error": "relay not found"})
            else:
                self.send_json(200, self._desired_response(relay_id))
        elif path == "/api/v1/desired":
            self.send_json(200, self._desired_response())
        elif path == "/api/v1/relays":
            self.send_json(200, {"relays": self.server.store.list_relays()})
        elif path.startswith("/api/v1/relays/") and path.count("/") == 4:
            relay_id = urllib.parse.unquote(path.split("/")[4])
            relay = self.server.store.get_relay(relay_id)
            self.send_json(200 if relay else 404, relay or {"error": "relay not found"})
        elif path == "/api/v1/relay-groups":
            self.send_json(200, {"groups": self.server.store.list_relay_groups()})
        elif path.startswith("/api/v1/relay-groups/") and path.endswith("/policies"):
            group_id = path.split("/")[4]
            self.send_json(200, {"policies": self.server.store.list_group_policies(group_id)})
        elif path == "/api/v1/targeted-releases":
            if not self.require_auth():
                return
            self.send_json(200, {"targets": self.server.store.list_targeted_releases()})
        elif path == "/api/v1/edges":
            self.send_json(200, {"edges": self.server.store.list_edges()})
        elif path.startswith("/api/v1/edges/") and path.endswith("/env"):
            if not self.require_auth():
                return
            edge_id = urllib.parse.unquote(path.split("/")[4])
            edge = self.server.store.get_edge(edge_id, include_sensitive=True)
            if not edge:
                self.send_json(404, {"error": "edge not found"})
            else:
                metadata = edge.get("metadata") or {}
                if "env_content" in metadata:
                    self.send_json(200, {"edge_id": edge_id, "content": str(metadata.get("env_content") or ""), "updated_at": metadata.get("env_updated_at")})
                else:
                    command_id = self.server.store.add_command(edge["relay_id"], edge_id, "edge.env.read", {})
                    self.send_json(202, {"edge_id": edge_id, "pending": True, "command_id": command_id})
        elif path.startswith("/api/v1/edges/") and path.count("/") == 4:
            edge_id = urllib.parse.unquote(path.split("/")[4])
            edge = self.server.store.get_edge(edge_id)
            self.send_json(200 if edge else 404, edge or {"error": "edge not found"})
        elif path.startswith("/api/v1/commands/"):
            if not self.require_auth():
                return
            command_id = urllib.parse.unquote(path.split("/")[4])
            command = self.server.store.get_command(command_id)
            self.send_json(200 if command else 404, command or {"error": "command not found"})
        elif path == "/api/v1/sources":
            if not self.require_auth():
                return
            self.send_json(200, {"sources": self.server.store.list_sources()})
        elif path.startswith("/api/v1/sources/") and path.endswith("/test"):
            if not self.require_auth():
                return
            source_id = path.split("/")[4]
            source = self.server.store.get_source(source_id, include_secret=True)
            if not source:
                self.send_json(404, {"error": "source not found"})
            else:
                try:
                    source["secret"] = unprotect_secret(source.get("secret"), self.server.secret_key)
                    variants = [("generic", source.get("url"))]
                    variants += [(arch, source.get(field)) for arch, field in (("amd64", "amd64_url"), ("arm64", "arm64_url"))]
                    checked = []
                    for arch, url in variants:
                        if not url:
                            continue
                        headers = {}
                        if source.get("auth_type") == "basic" and source.get("username"):
                            headers["Authorization"] = "Basic " + base64.b64encode(f"{source['username']}:{source['secret']}".encode()).decode()
                        elif source.get("auth_type") == "bearer" and source.get("secret"):
                            headers["Authorization"] = "Bearer " + str(source["secret"])
                        headers["Range"] = "bytes=0-0"
                        request = urllib.request.Request(str(url), headers=headers, method="GET")
                        try:
                            with urllib.request.urlopen(request, timeout=10) as response:
                                checked.append({"arch": arch, "url": url, "status": response.status})
                        except urllib.error.HTTPError as exc:
                            # Directory indexes are often disabled; 401/403/404
                            # still prove that the configured host/path is reachable.
                            if exc.code in {401, 403, 404}:
                                checked.append({"arch": arch, "url": url, "status": exc.code, "reachable": True})
                            else:
                                raise
                    self.server.store.update_source_sync(source_id, "OK", "")
                    actor = self.current_user() or {"username": "system"}
                    self.server.store.audit("source.test", actor["username"], {"source_id": source_id, "status": "OK"})
                    self.send_json(200, {"ok": True, "checked": checked})
                except Exception as exc:
                    self.server.store.update_source_sync(source_id, "FAILED", str(exc))
                    actor = self.current_user() or {"username": "system"}
                    self.server.store.audit("source.test", actor["username"], {"source_id": source_id, "status": "FAILED", "error": str(exc)[:200]})
                    self.send_json(502, {"error": f"source connection failed: {exc}"})
        elif path.startswith("/api/v1/sources/") and path.endswith("/relay"):
            source_id = path.split("/")[4]
            rows = [row for row in self.server.store.list_sources(include_secret=True) if row["id"] == source_id]
            if not rows:
                self.send_json(404, {"error": "source not found"})
            else:
                source = rows[0]
                relay_id = _header_value(self.headers, "Node")
                if relay_id and not self.server.store.source_allowed_for_relay(relay_id, source_id):
                    self.send_json(403, {"error": "source is not allowed for this relay group"})
                    return
                source["secret"] = unprotect_secret(source.get("secret"), self.server.secret_key)
                self.send_json(200, source)
        elif path == "/api/v1/audit":
            limit, before, after = self._page()
            rows = self.server.store.list_audit(limit, before, after)
            self.send_json(200, {"events": rows, "next_cursor": rows[-1]["created_at"] if len(rows) == limit else None})
        elif path == "/api/v1/deployments":
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            limit, before, after = self._page()
            rows = self.server.store.list_deployments((query.get("edge_id") or [None])[0], limit, (query.get("relay_id") or [None])[0], before, after)
            self.send_json(200, {"deployments": rows, "next_cursor": rows[-1]["created_at"] if len(rows) == limit else None})
        elif path == "/api/v1/packages":
            if not self.require_auth():
                return
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            limit, _, _ = self._page()
            rows = self.server.store.list_package_artifacts((query.get("app") or [None])[0], (query.get("version") or [None])[0], limit)
            self.send_json(200, {"packages": rows, "next_cursor": None})
        elif path.startswith("/api/v1/relays/") and path.endswith("/commands"):
            relay_id = path.split("/")[4]
            self.send_json(200, {"commands": self.server.store.pending_commands(relay_id)})
        else:
            self.send_json(404, {"error": "not found"})

    def serve_download(self, head_only: bool = False) -> None:
        """Serve a safe, nginx-like static download directory."""
        root = Path(getattr(self.server, "download_root", "/var/lib/ez-pull/files")).resolve()
        root.mkdir(parents=True, exist_ok=True)
        request_path = urllib.parse.urlsplit(self.path).path
        if request_path == "/download":
            self.send_response(301)
            self.send_header("Location", "/download/")
            self.end_headers()
            return
        if not self.download_authorized():
            self.send_auth_error()
            return
        relative = urllib.parse.unquote(request_path[len("/download/"):])
        if not relative or relative.endswith("/"):
            directory = self._safe_download_path(root, relative.rstrip("/"))
            if directory is None or not directory.is_dir():
                self.send_json(404, {"error": "directory not found"})
                return
            entries = self._directory_entries(root, directory, relative.rstrip("/"))
            self.send_json(200, {"path": relative.rstrip("/") or "", "entries": entries})
            return
        target = self._safe_download_path(root, relative)
        if target is None or not target.is_file():
            self.send_json(404, {"error": "file not found"})
            return
        self._serve_download_file(target, head_only)

    @staticmethod
    def _safe_download_path(root: Path, relative: str) -> Optional[Path]:
        relative = relative.replace("\\", "/")
        parts = [part for part in posixpath.normpath(relative).split("/") if part not in ("", ".")]
        if any(part == ".." for part in parts):
            return None
        candidate = (root.joinpath(*parts)).resolve()
        try:
            if os.path.commonpath([str(root), str(candidate)]) != str(root):
                return None
        except ValueError:
            return None
        return candidate

    @staticmethod
    def _directory_entries(root: Path, directory: Path, relative: str) -> list[dict]:
        entries = []
        for child in sorted(directory.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())):
            try:
                resolved = child.resolve()
                if os.path.commonpath([str(root), str(resolved)]) != str(root):
                    continue
            except ValueError:
                continue
            is_dir = child.is_dir()
            child_path = "/".join(part for part in [relative.strip("/"), child.name] if part)
            entries.append({
                "name": child.name,
                "path": child_path + ("/" if is_dir else ""),
                "type": "directory" if is_dir else "file",
                "size": None if is_dir else child.stat().st_size,
            })
        return entries

    def _serve_download_file(self, target: Path, head_only: bool) -> None:
        size = target.stat().st_size
        modified = target.stat().st_mtime
        etag = '"%x-%x"' % (int(modified), size)
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        start, end = 0, size - 1
        status = 200
        range_header = self.headers.get("Range")
        if range_header:
            parsed = self._parse_range(range_header, size)
            if parsed is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            start, end = parsed
            status = 206
        length = max(0, end - start + 1)
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", formatdate(modified, usegmt=True))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "public, max-age=31536000, immutable" if "/packages/" in str(target) else "private, max-age=0")
        self.send_header("Content-Disposition", f"attachment; filename=\"{target.name.replace(chr(34), '')}\"")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head_only:
            return
        with target.open("rb") as stream:
            stream.seek(start)
            remaining = length
            while remaining:
                chunk = stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    @staticmethod
    def _parse_range(value: str, size: int) -> Optional[tuple[int, int]]:
        if size <= 0 or not value.startswith("bytes=") or "," in value:
            return None
        spec = value[6:].strip()
        start_text, sep, end_text = spec.partition("-")
        if not sep:
            return None
        try:
            if not start_text:
                suffix = int(end_text)
                if suffix <= 0:
                    return None
                return max(0, size - suffix), size - 1
            start = int(start_text)
            end = int(end_text) if end_text else size - 1
        except ValueError:
            return None
        if start < 0 or start >= size or end < start:
            return None
        return start, min(end, size - 1)

    def do_POST(self) -> None:
        try:
            path = self.path.split("?", 1)[0]
            if path == "/api/v1/packages/upload":
                if not self.require_auth():
                    return
                self.handle_package_upload()
                return
            payload = read_json(self.body())
            if not self.require_auth():
                return
            if path.startswith("/api/v1/packages/") and path.endswith("/delete"):
                if not self.require_auth():
                    return
                parts = path.split("/")
                if len(parts) != 7 or parts[3] != "packages" or parts[6] != "delete":
                    self.send_json(404, {"error": "package release not found"})
                    return
                app = safe_package_component(urllib.parse.unquote(parts[4]), "app")
                version = safe_package_component(urllib.parse.unquote(parts[5]), "version")
                artifacts = self.server.store.list_package_artifacts(app, version, MAX_PAGE_SIZE)
                if not artifacts:
                    self.send_json(404, {"error": "package release not found"})
                    return
                if self.server.store.targeted_release_exists(app, version):
                    self.send_json(409, {"error": "cannot delete a currently targeted release; delete the targeted release first"})
                    return
                root = Path(getattr(self.server, "download_root", "/var/lib/ez-pull/files")).resolve()
                storage = getattr(self.server, "package_storage", None) or LocalPackageStorage(str(root))
                deleted = self.server.store.delete_package_release(app, version)
                for artifact in artifacts:
                    storage.delete(str(artifact.get("relative_path") or ""))
                storage.delete_dir(f"packages/{app}/{version}")
                storage.delete_dir(f"packages/{app}")
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("package.release.delete", actor["username"], {"app": app, "version": version, "artifact_count": deleted})
                self.send_json(200, {"ok": True, "app": app, "version": version, "deleted": deleted})
                return
            if path.startswith("/api/v1/edges/") and path.endswith("/env"):
                if not self.require_auth():
                    return
                parts = path.split("/")
                if len(parts) != 6:
                    self.send_json(404, {"error": "edge not found"})
                    return
                edge_id = urllib.parse.unquote(parts[4])
                edge = self.server.store.get_edge(edge_id)
                if not edge:
                    self.send_json(404, {"error": "edge not found"})
                    return
                content = str(payload.get("content") or "")
                if "\x00" in content:
                    raise ValueError(".env content contains NUL byte")
                if len(content.encode("utf-8")) > 65536:
                    raise ValueError(".env content exceeds 64 KiB")
                command_id = self.server.store.add_command(edge["relay_id"], edge_id, "edge.env.update", {"content": content, "restart": True})
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("edge.env.update.request", actor["username"], {"edge_id": edge_id, "relay_id": edge["relay_id"], "command_id": command_id, "bytes": len(content.encode("utf-8")), "restart": True})
                self.send_json(202, {"ok": True, "edge_id": edge_id, "command_id": command_id, "status": "PENDING"})
                return
            if path == "/api/v1/register/relay":
                relay_id = payload.get("id") or str(uuid.uuid4())
                relay_token = str(payload.get("relay_token") or "")
                # The enrollment token may create relays but must not take over
                # one that is already bound to a different relay token. Token
                # rotation therefore requires the server admin token.
                if (relay_token
                        and self.server.store.relay_token_registered(relay_id)
                        and not self.server.store.verify_relay_token(relay_id, relay_token)
                        and getattr(self, "_auth_kind", "") != "admin"):
                    self.send_json(409, {"error": "relay id is already registered with a different token"})
                    return
                self.server.store.register_relay(relay_id, payload.get("name", relay_id), payload.get("base_url", ""), payload)
                self.send_json(200, {"id": relay_id, "role": "relay"})
                return
            if path == "/api/v1/register/edge":
                edge_id = payload.get("id") or str(uuid.uuid4())
                relay_id = str(payload.get("relay_id") or "")
                if not relay_id or _header_value(self.headers, "Node") != relay_id or not self.server.store.is_known_relay(relay_id):
                    self.send_json(403, {"error": "edge registration must be forwarded by its registered relay"})
                    return
                self.server.store.register_edge(edge_id, relay_id, payload.get("name", edge_id), payload.get("arch", "amd64"), payload)
                self.send_json(200, {"id": edge_id, "role": "edge"})
                return
            if path.startswith("/api/v1/relays/") and path.endswith("/telemetry/batch"):
                relay_id = path.split("/")[4]
                if not self.server.store.is_known_relay(relay_id):
                    self.send_json(404, {"error": "relay not found"})
                    return
                if len(self._body_bytes) > MAX_TELEMETRY_BATCH_BYTES:
                    self.send_json(413, {"error": "telemetry batch exceeds 1 MB"})
                    return
                events = payload.get("events") or []
                if len(events) > MAX_TELEMETRY_EVENTS:
                    self.send_json(413, {"error": "telemetry batch item limit exceeded"})
                    return
                limiter = self._acquire_relay_slot(relay_id)
                if limiter is None:
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Retry-After", "5")
                    body = json_bytes({"error": "relay telemetry concurrency limit", "retry_after": 5})
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers(); self.wfile.write(body)
                    return
                try:
                    response = self.server.store.ingest_batch_detailed(relay_id, payload, hashlib.sha256(self._body_bytes).hexdigest())
                    self.send_json(200, response)
                finally:
                    limiter.release()
                return
            if path.startswith("/api/v1/relays/") and path.endswith("/heartbeat"):
                relay_id = path.split("/")[4]
                self.server.store.touch_relay(relay_id, str(payload.get("sync_status") or "ONLINE"), str(payload.get("sync_package") or ""))
                self.send_json(200, {"ok": True, "server_time": now_ms()})
                return
            if path.startswith("/api/v1/commands/") and path.endswith("/ack"):
                command_id = path.split("/")[4]
                if getattr(self, "_auth_kind", "") == "relay":
                    command = self.server.store.get_command(command_id)
                    if not command or str(command.get("relay_id") or "") != getattr(self, "_auth_node_id", ""):
                        self.send_json(404, {"error": "command not found"})
                        return
                self.server.store.ack_command(command_id, payload.get("status", "ACKED"), payload.get("result") or {})
                self.send_json(200, {"ok": True})
                return
            if path == "/api/v1/sources":
                if not self.require_auth():
                    return
                self.send_json(410, {"error": "external package sources are disabled; upload packages to the server instead"})
                return
            if path == "/api/v1/relay-groups":
                if not self.require_auth():
                    return
                group_id = self.server.store.upsert_relay_group(payload)
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("relay_group.upsert", actor["username"], {"group_id": group_id, "pull_mode": payload.get("pull_mode", "latest"), "source_ids": payload.get("source_ids") or []})
                self.send_json(200, {"id": group_id})
                return
            if path == "/api/v1/targeted-releases":
                if not self.require_auth():
                    return
                group_ids = payload.get("group_ids") or []
                if isinstance(group_ids, str):
                    group_ids = [item.strip() for item in group_ids.split(",") if item.strip()]
                target_id = self.server.store.upsert_targeted_release(
                    str(payload.get("app") or ""),
                    str(payload.get("version") or ""),
                    group_ids,
                    config=payload.get("config") or {},
                    release_id=payload.get("id"),
                )
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("targeted_release.upsert", actor["username"], {"id": target_id, "app": payload.get("app"), "version": payload.get("version"), "group_ids": [str(item) for item in group_ids]})
                self.send_json(200, {"id": target_id})
                return
            if path.startswith("/api/v1/targeted-releases/") and path.endswith("/delete"):
                if not self.require_auth():
                    return
                target_id = urllib.parse.unquote(path.split("/")[4])
                if not self.server.store.delete_targeted_release(target_id):
                    self.send_json(404, {"error": "targeted release not found"})
                    return
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("targeted_release.delete", actor["username"], {"id": target_id})
                self.send_json(200, {"ok": True, "id": target_id})
                return
            if path.startswith("/api/v1/relay-groups/") and path.endswith("/policies"):
                if not self.require_auth():
                    return
                group_id = path.split("/")[4]
                self.server.store.upsert_group_policy(group_id, payload)
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("relay_group.policy.upsert", actor["username"], {"group_id": group_id, "app": payload.get("app"), "pull_mode": payload.get("pull_mode", "latest"), "source_ids": payload.get("source_ids") or []})
                self.send_json(200, {"ok": True})
                return
            if path.startswith("/api/v1/relay-groups/") and path.endswith("/policies/delete"):
                if not self.require_auth():
                    return
                group_id = path.split("/")[4]
                app = str(payload.get("app") or "")
                if not app:
                    raise ValueError("app is required")
                self.server.store.delete_group_policy(group_id, app)
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("relay_group.policy.delete", actor["username"], {"group_id": group_id, "app": app})
                self.send_json(200, {"ok": True})
                return
            if path.startswith("/api/v1/relay-groups/") and path.endswith("/delete"):
                if not self.require_auth():
                    return
                group_id = path.split("/")[4]
                self.server.store.delete_relay_group(group_id)
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("relay_group.delete", actor["username"], {"group_id": group_id})
                self.send_json(200, {"ok": True})
                return
            if path.startswith("/api/v1/relays/") and path.endswith("/group"):
                if not self.require_auth():
                    return
                relay_id = path.split("/")[4]
                self.server.store.assign_relay_group(relay_id, str(payload.get("group_id") or "") or None)
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("relay.group.assign", actor["username"], {"relay_id": relay_id, "group_id": payload.get("group_id")})
                self.send_json(200, {"ok": True})
                return
            if path == "/api/v1/relays/offline/delete":
                if not self.require_auth():
                    return
                result = self.server.store.purge_offline_relays()
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("relay.purge_offline", actor["username"], {"deleted": result["deleted"], "ids": result["ids"]})
                self.send_json(200, {"ok": True, **result})
                return
            if path == "/api/v1/edges/offline/delete":
                if not self.require_auth():
                    return
                result = self.server.store.purge_offline_edges()
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("edge.purge_offline", actor["username"], {"deleted": result["deleted"], "ids": result["ids"]})
                self.send_json(200, {"ok": True, **result})
                return
            if path.startswith("/api/v1/relays/") and path.endswith("/delete"):
                if not self.require_auth():
                    return
                relay_id = urllib.parse.unquote(path.split("/")[4])
                deleted = self.server.store.delete_relay(relay_id)
                if not deleted:
                    self.send_json(404, {"error": "relay not found"})
                    return
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("relay.delete", actor["username"], {"relay_id": relay_id})
                self.send_json(200, {"ok": True, "id": relay_id, "deleted": deleted})
                return
            if path.startswith("/api/v1/edges/") and path.endswith("/delete"):
                if not self.require_auth():
                    return
                edge_id = urllib.parse.unquote(path.split("/")[4])
                deleted = self.server.store.delete_edge(edge_id)
                if not deleted:
                    self.send_json(404, {"error": "edge not found"})
                    return
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("edge.delete", actor["username"], {"edge_id": edge_id})
                self.send_json(200, {"ok": True, "id": edge_id, "deleted": deleted})
                return
            if path.startswith("/api/v1/sources/") and path.endswith("/delete"):
                if not self.require_auth():
                    return
                source_id = path.split("/")[4]
                self.server.store.delete_source(source_id)
                actor = self.current_user() or {"username": "system"}
                self.server.store.audit("source.delete", actor["username"], {"source_id": source_id})
                self.send_json(200, {"ok": True})
                return
            self.send_json(404, {"error": "not found"})
        except PackageUploadError as exc:
            self.send_json(exc.status, exc.payload())
        except (KeyError, ValueError, json.JSONDecodeError) as exc:
            self.send_json(400, {"error": str(exc)})
        except Exception:
            LOG.error("server request failed", exc_info=True)
            self.send_json(500, {"error": "internal error"})

    def handle_package_upload(self) -> None:
        fields, upload_item = parse_package_upload(self, include_fields=True)
        app, version, arch = (fields.get(key, "") for key in ("app", "version", "arch"))
        original_name = upload_item.filename
        try:
            description = fields.get("description", "").strip()
            if len(description) > 10000:
                raise ValueError("描述不能超过 10000 字符")
            stream = upload_item.file
            try:
                app = safe_package_component(app, "app")
                version = safe_package_component(version, "version")
            except ValueError as exc:
                raise PackageUploadError(
                    400,
                    "PACKAGE_INVALID_COMPONENT",
                    "应用名或版本不合法，只能包含字母、数字和 . _ + -",
                    str(exc),
                ) from exc
            if arch not in {"amd64", "arm64", "auto"}:
                raise PackageUploadError(
                    400,
                    "PACKAGE_ARCH_INVALID",
                    "CPU 架构必须是 amd64、arm64 或 auto",
                    f"invalid arch: {arch}",
                )
            root = Path(getattr(self.server, "download_root", "/var/lib/ez-pull/files")).resolve()
            storage = getattr(self.server, "package_storage", None) or LocalPackageStorage(str(root))
            free_space = shutil.disk_usage(root.parent if root.parent.exists() else root).free
            declared = int(self.headers.get("Content-Length", "0") or 0)
            if declared and free_space < declared * 2:
                raise PackageUploadError(
                    400,
                    "PACKAGE_DISK_INSUFFICIENT",
                    "服务器磁盘空间不足，无法保存部署包，请稍后重试或联系管理员",
                    "insufficient disk space for safe upload",
                )
            package_dir = root / "packages" / app / version
            package_dir.mkdir(parents=True, exist_ok=True)
            temporary = package_dir / f".{arch}.{uuid.uuid4().hex}.upload"
            digest = hashlib.sha256()
            size = 0
            try:
                with temporary.open("wb") as output:
                    while True:
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        digest.update(chunk)
                        output.write(chunk)
                try:
                    model_hashes = validate_package_archive(temporary, expected_app=app, expected_version=version, expected_arch=None if arch == "auto" else arch)
                    if arch == "auto":
                        arch = detect_package_arch(temporary) or ""
                except (ValueError, tarfile.TarError) as exc:
                    raise package_upload_error_from_validation(exc) from exc
                if arch not in {"amd64", "arm64"}:
                    raise PackageUploadError(
                        400,
                        "PACKAGE_ARCH_INVALID",
                        "部署包 manifest 未声明有效架构（amd64 或 arm64）",
                        "manifest must declare arch as amd64 or arm64 when upload uses auto detection",
                    )
                relative_path = f"packages/{app}/{version}/{arch}.tar"
                existing = self.server.store.get_package_artifact(app, version, arch)
                if existing or storage.exists(relative_path):
                    if existing and existing.get("sha256") == digest.hexdigest():
                        # Re-uploading identical bytes can backfill model hashes for older records.
                        metadata = json.loads(existing["metadata"])
                        if any(metadata.get(key) != value for key, value in model_hashes.items()):
                            self.server.store.upsert_package_artifact(
                                app, version, arch, existing["relative_path"], existing["sha256"], existing["size"],
                                source_id=existing.get("source_id"), metadata={**metadata, **model_hashes},
                            )
                        temporary.unlink(missing_ok=True)
                        self.send_json(200, {"app": app, "version": version, "arch": arch, "size": existing.get("size", size), "sha256": existing["sha256"], **model_hashes, "path": "/" + relative_path, "unchanged": True})
                        return
                    raise PackageUploadError(
                        409,
                        "PACKAGE_IMMUTABLE",
                        "该应用版本已存在不同内容的部署包；部署包不可覆盖，请发布新版本后重新上传",
                        "immutable package already exists; publish a new version",
                    )
                storage.save_temp(temporary, relative_path)
            except Exception:
                temporary.unlink(missing_ok=True)
                raise
            else:
                temporary.unlink(missing_ok=True)
            self.server.store.upsert_package_artifact(app, version, arch, relative_path, digest.hexdigest(), size, metadata={"filename": original_name or f"{arch}.tar", "description": description, "uploaded_by": (self.current_user() or {"username": "system"})["username"], **model_hashes})
            actor = self.current_user() or {"username": "system"}
            self.server.store.audit("package.upload", actor["username"], {"app": app, "version": version, "arch": arch, "size": size, "sha256": digest.hexdigest(), **model_hashes})
            self.send_json(201, {"app": app, "version": version, "arch": arch, "size": size, "sha256": digest.hexdigest(), **model_hashes, "path": "/" + relative_path, "download_url": "/download/" + relative_path})
        finally:
            upload_item.cleanup()



