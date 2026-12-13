from __future__ import annotations

import json
import re
import time
import urllib.parse
from typing import Any, Dict

def now_ms() -> int:
    return int(time.time() * 1000)


def json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def read_json(body: bytes) -> Dict[str, Any]:
    if not body:
        return {}
    value = json.loads(body.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("JSON object required")
    return value


def safe_package_component(value: str, field: str) -> str:
    value = str(value or "").strip()
    if not value or value in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+\-]{0,127}", value):
        raise ValueError(f"invalid {field}")
    return value


def version_key(value: str) -> tuple:
    """Return a deterministic, human-friendly ordering key for release versions."""
    parts = re.split(r"[._+\-]", str(value or "").strip())
    key = []
    for part in parts:
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part.lower()))
    return tuple(key)


def package_source_url(base_url: str, app: str, version: str, arch: str) -> str:
    """Build an artifact URL from a package-source directory.

    Directory sources use ``<base>/<app>/<version>/<arch>.tar``. Sources that
    end in a tar/archive filename remain valid as direct artifact URLs.
    Explicit ``{app}``, ``{version}``, and ``{arch}`` templates are also
    accepted for repositories with a different layout.
    """
    base = str(base_url or "").strip()
    if not base:
        return ""
    if any(token in base for token in ("{app}", "{version}", "{arch}")):
        return base.replace("{app}", urllib.parse.quote(str(app), safe="")) \
            .replace("{version}", urllib.parse.quote(str(version), safe="")) \
            .replace("{arch}", urllib.parse.quote(str(arch), safe=""))
    parsed = urllib.parse.urlsplit(base)
    if parsed.path.lower().endswith((".tar", ".tar.gz", ".tgz")):
        return base
    suffix = "/".join(urllib.parse.quote(str(item), safe="") for item in (app, version, f"{arch}.tar"))
    path = parsed.path.rstrip("/") + "/" + suffix
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default
