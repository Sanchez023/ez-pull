from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
import uuid
from typing import Optional

SECRET_AAD = b"ez-pull/source-secret/v2"


def protect_secret(value: str, key: str) -> str:
    """Authenticated encryption for package-source credentials.

    The preferred format uses AES-GCM under the versioned ``v2`` envelope.
    """
    if not key or key in {"change-this-secret", "replace-with-a-long-random-key"}:
        raise ValueError("EZ_PULL_SECRET_KEY must be changed before storing secrets")
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:  # pragma: no cover - exercised only in minimal images
        raise RuntimeError("cryptography is required to protect package-source secrets") from exc
    raw_key = hashlib.sha256(key.encode()).digest()
    nonce = secrets.token_bytes(12)
    encrypted = AESGCM(raw_key).encrypt(nonce, value.encode(), SECRET_AAD)
    return "enc:" + base64.urlsafe_b64encode(b"v2" + nonce + encrypted).decode()


def unprotect_secret(value: Optional[str], key: str) -> str:
    if not value:
        return ""
    if value.startswith("enc2:") or value.startswith("enc:"):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            prefix_len = 5 if value.startswith("enc2:") else 4
            encoded = value[prefix_len:]
            # Tolerate values whose base64 padding was stripped by an import.
            raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            if raw.startswith(b"v2"):
                raw = raw[2:]
                nonce, encrypted = raw[:12], raw[12:]
            else:
                raise ValueError("unsupported protected secret format")
            raw_key = hashlib.sha256(key.encode()).digest()
            return AESGCM(raw_key).decrypt(nonce, encrypted, SECRET_AAD).decode()
        except Exception as exc:
            raise ValueError("invalid protected source secret") from exc
    return value


def signed_headers(token: str, method: str, path: str, node_id: str = "", body: bytes = b"", request_id: Optional[str] = None) -> dict:
    timestamp = str(int(time.time()))
    request_id = request_id or str(uuid.uuid4())
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = f"v2\n{timestamp}\n{method.upper()}\n{path}\n{node_id}\n{request_id}\n{body_hash}".encode()
    signature = hmac.new(token.encode(), canonical, hashlib.sha256).hexdigest()
    fields = {
        "Timestamp": timestamp,
        "Signature": signature,
        "Protocol": "2",
        "Request-Id": request_id,
        "Body-SHA256": body_hash,
    }
    if node_id:
        fields["Node"] = node_id
    headers = {"Authorization": f"Bearer {token}"}
    for name, value in fields.items():
        headers[f"X-EzPull-{name}"] = value
    return headers
