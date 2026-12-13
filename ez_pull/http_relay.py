from __future__ import annotations

import base64
import http.server
import json
import os
import random
import shutil
import threading
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional

from .auth import AuthMixin
from .constants import (
    APP_VERSION,
    CONTROL_APP,
    LOG,
    MAX_TELEMETRY_BATCH_BYTES,
    MAX_TELEMETRY_EVENTS,
    RETAINED_RELEASES,
)
from .security import signed_headers
from .self_update import SelfUpdateState, SelfUpdater
from .store import Store
from .util import json_bytes, now_ms, package_source_url, read_json, version_key

class RelayHandler(AuthMixin, http.server.BaseHTTPRequestHandler):
    server_version = "EzPullRelay/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("relay %s - %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self.send_json(200, {"ok": True, "role": "relay", "id": self.server.relay_id})
            return
        if not self.require_token():
            return
        path = self.path.split("?", 1)[0]
        if path == "/relay/v1/desired":
            self.send_json(200, {"desired": self.server.desired})
        elif path.startswith("/relay/v1/edges/") and path.endswith("/desired"):
            self.send_json(200, {"desired": self.server.desired})
        elif path == "/relay/v1/commands":
            self.send_json(200, {"commands": self.server.edge_commands})
        elif path.startswith("/relay/v1/packages/"):
            parts = path.split("/")
            if len(parts) not in {6, 7}:
                self.send_json(404, {"error": "package not found"})
                return
            if len(parts) == 7:
                package_file = (self.server.package_root / parts[4] / parts[5] / parts[6]).resolve()
                if not package_file.is_file():
                    generic_file = (self.server.package_root / parts[4] / parts[5] / "generic.tar").resolve()
                    if generic_file.is_file():
                        package_file = generic_file
            else:
                filename = parts[5] if parts[5].endswith(".tar") else f"{parts[5]}.tar"
                package_file = (self.server.package_root / parts[4] / filename).resolve()
            root = self.server.package_root.resolve()
            if os.path.commonpath([str(root), str(package_file)]) != str(root) or not package_file.is_file():
                self.send_json(404, {"error": "package not found"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/x-tar")
            self.send_header("Content-Length", str(package_file.stat().st_size))
            self.end_headers()
            with package_file.open("rb") as stream:
                shutil.copyfileobj(stream, self.wfile)
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self.require_token():
            return
        try:
            payload = read_json(self.body())
            path = self.path.split("?", 1)[0]
            if path == "/relay/v1/register":
                edge_id = payload.get("id") or str(uuid.uuid4())
                payload["id"] = edge_id
                payload["relay_id"] = self.server.relay_id
                result = self.server.forward("/api/v1/register/edge", payload)
                self.server.edge_ids.add(edge_id)
                self.send_json(200, result)
                return
            if path.startswith("/relay/v1/edges/") and path.endswith("/telemetry"):
                edge_id = path.split("/")[4]
                self.server.accept_edge_telemetry(edge_id, payload)
                self.send_json(202, {"queued": True})
                return
            if path.startswith("/relay/v1/edges/") and path.endswith("/command-ack"):
                command_id = str(payload.get("command_id") or "")
                if command_id:
                    self.server.forward(f"/api/v1/commands/{urllib.parse.quote(command_id)}/ack", payload)
                self.send_json(200, {"ok": True})
                return
            self.send_json(404, {"error": "not found"})
        except Exception as exc:
            LOG.exception("relay request failed")
            self.send_json(400, {"error": str(exc)})


class RelayHTTPServer(http.server.ThreadingHTTPServer):
    def __init__(self, addr: tuple, handler, relay_id: str, token: str, store: Store, server_url: str, package_root: str, server_token: Optional[str] = None, relay_token: Optional[str] = None):
        super().__init__(addr, handler)
        self.relay_id = relay_id
        self.auth_token = token
        self.server_token = server_token or token
        self.relay_token = relay_token or token
        self.store = store
        self.server_url = server_url.rstrip("/")
        self.package_root = Path(package_root)
        self.package_root.mkdir(parents=True, exist_ok=True)
        self.desired: list[dict] = []
        self.edge_ids: set[str] = set()
        self.edge_commands: list[dict] = []
        self.dirty_edges: set[str] = set()
        self._stop = threading.Event()
        self._flush_lock = threading.Lock()
        self._event_seq: dict[str, int] = {}
        self._flush_failures = 0
        self._sync_failures = 0
        self._package_failures = 0
        self.sync_status = "ONLINE"
        self.sync_package = ""

    def forward(self, path: str, payload: dict) -> dict:
        body = json_bytes(payload)
        headers = signed_headers(self.relay_token, "POST", path, self.relay_id, body=body)
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.server_url + path, data=body, method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    def accept_edge_telemetry(self, edge_id: str, payload: dict) -> None:
        self.store.put_snapshot(edge_id, self.relay_id, {"edge_id": edge_id, **payload})
        if "env_content" in payload:
            self.store.update_edge_metadata(edge_id, {"env_content": str(payload.get("env_content") or "")[:65536], "env_updated_at": now_ms()})
        self.dirty_edges.add(edge_id)
        for event in payload.get("events") or []:
            seq = self.store.next_relay_event_seq(edge_id, int(event.get("seq") or 0) or None)
            self.store.put_event(self.relay_id, edge_id, seq, event.get("type", "UNKNOWN"), event.get("payload") or {}, event.get("id"))


def relay_flush_loop(server: RelayHTTPServer, interval: float = 5.0) -> None:
    while not server._stop.wait(interval):
        try:
            relay_flush_once(server)
            server._flush_failures = 0
        except Exception as exc:
            server._flush_failures = min(server._flush_failures + 1, 8)
            LOG.warning("relay upload deferred: %s", exc)
            delay = min(300.0, interval * (2 ** server._flush_failures) + random.random() * interval)
            if server._stop.wait(delay):
                return


def relay_flush_once(server: RelayHTTPServer) -> dict:
    with server._flush_lock:
        snapshots = server.store.pending_snapshots(server.relay_id)
        events = server.store.pending_events(server.relay_id)
        if not (snapshots or events):
            return {"sent": False, "snapshots": 0, "events": 0, "logs": 0}
        batch = {"schema_version": 2, "relay_id": server.relay_id, "batch_id": str(uuid.uuid4()), "snapshots": snapshots, "events": events, "logs": []}
        while len(json_bytes(batch)) > MAX_TELEMETRY_BATCH_BYTES and batch["snapshots"]:
            batch["snapshots"].pop()
        if len(json_bytes(batch)) > MAX_TELEMETRY_BATCH_BYTES:
            raise RuntimeError("telemetry batch cannot fit within 1 MB")
        result = server.forward(f"/api/v1/relays/{server.relay_id}/telemetry/batch", batch)
        acknowledged_ids = set(result.get("acknowledged_event_ids") or [])
        if not acknowledged_ids and result.get("acknowledged_events", 0) >= len(batch["events"]):
            acknowledged_ids = {event["id"] for event in batch["events"]}
        server.store.delete_events(server.relay_id, acknowledged_ids)
        if result.get("acknowledged_events", 0) >= len(batch["events"]):
            server.store.mark_snapshots_delivered([snapshot.get("edge_id") for snapshot in batch["snapshots"]])
        server.dirty_edges.clear()
        return {"sent": True, "snapshots": len(batch["snapshots"]), "events": len(batch["events"]), "logs": 0}


def relay_sync_loop(server: RelayHTTPServer, interval: float = 10.0) -> None:
    while not server._stop.wait(interval):
        try:
            server.forward(
                f"/api/v1/relays/{server.relay_id}/heartbeat",
                {
                    "relay_id": server.relay_id,
                    "sync_status": getattr(server, "sync_status", "ONLINE") or "ONLINE",
                    "sync_package": getattr(server, "sync_package", "") or "",
                },
            )
            path = f"/api/v1/relays/{server.relay_id}/desired"
            req = urllib.request.Request(server.server_url + path, headers=signed_headers(server.relay_token, "GET", path, server.relay_id, body=b""))
            with urllib.request.urlopen(req, timeout=10) as response:
                server.desired = json.loads(response.read().decode("utf-8")).get("desired", [])
            path = f"/api/v1/relays/{server.relay_id}/commands"
            req = urllib.request.Request(server.server_url + path, headers=signed_headers(server.relay_token, "GET", path, server.relay_id, body=b""))
            with urllib.request.urlopen(req, timeout=10) as response:
                server.edge_commands = json.loads(response.read().decode("utf-8")).get("commands", [])
            server._sync_failures = 0
        except Exception as exc:
            server._sync_failures = min(server._sync_failures + 1, 8)
            LOG.warning("relay sync deferred: %s", exc)
            delay = min(300.0, interval * (2 ** server._sync_failures) + random.random() * interval)
            if server._stop.wait(delay):
                return


def relay_self_update_check(server: RelayHTTPServer) -> None:
    """Apply a control-program release already cached by the package sync."""
    state = SelfUpdateState(server.package_root / "self-update.json")
    updater = SelfUpdater(state)
    for item in server.desired:
        if item.get("app") != CONTROL_APP or not item.get("version"):
            continue
        if not updater.should_apply(item):
            continue
        version = str(item["version"])
        control_app = str(item["app"])
        candidates = [
            server.package_root / control_app / version / "generic.tar",
            server.package_root / control_app / version / "amd64.tar",
            server.package_root / control_app / version / "arm64.tar",
            server.package_root / control_app / f"{version}.tar",
        ]
        package = next((path for path in candidates if path.is_file()), None)
        if package is None:
            continue
        LOG.info("applying control update version=%s current=%s", version, APP_VERSION)
        try:
            updater.update(package, version)
        except RuntimeError as exc:
            LOG.warning("relay control update failed version=%s: %s", version, exc)
        return


def relay_package_sync_loop(server: RelayHTTPServer, interval: float = 10.0) -> None:
    """Download desired packages without delaying the relay heartbeat."""
    while not server._stop.wait(interval):
        try:
            sync_packages(server)
            relay_self_update_check(server)
            prune_relay_packages(server)
            server._package_failures = 0
        except Exception as exc:
            server._package_failures = min(server._package_failures + 1, 8)
            LOG.warning("relay package sync deferred: %s", exc)
            delay = min(300.0, interval * (2 ** server._package_failures) + random.random() * interval)
            if server._stop.wait(delay):
                return
        finally:
            server.sync_status = "ONLINE"
            server.sync_package = ""


def sync_packages(server: RelayHTTPServer) -> None:
    """Cache desired packages on the relay; edge nodes never use the source URL."""
    relay_token = getattr(server, "relay_token", server.auth_token)
    server.sync_status = "ONLINE"
    server.sync_package = ""
    for item in server.desired:
        config = item.get("config") or {}
        package_urls = config.get("package_urls") or {}
        variants = [(str(arch), str(url)) for arch, url in package_urls.items() if url]
        if not variants and config.get("package_url"):
            variants = [("", str(config["package_url"]))]
        if not variants and config.get("package_paths"):
            base = server.server_url.rstrip("/") + "/download/"
            variants = [(str(arch), base + str(path).lstrip("/")) for arch, path in config["package_paths"].items() if path]
        source_auth_type = ""
        source_username = ""
        source_secret = ""
        if config.get("source_id"):
            source_id = str(config["source_id"])
            try:
                path = f"/api/v1/sources/{urllib.parse.quote(source_id)}/relay"
                request = urllib.request.Request(server.server_url + path, headers=signed_headers(relay_token, "GET", path, server.relay_id, body=b""))
                with urllib.request.urlopen(request, timeout=10) as response:
                    source = json.loads(response.read().decode("utf-8"))
                if not variants and source.get("url"):
                    variants = [("generic", str(source["url"]))]
                if not variants:
                    variants = [(arch, str(source[field])) for arch, field in (("amd64", "amd64_url"), ("arm64", "arm64_url")) if source.get(field)]
                source_auth_type = source.get("auth_type", "")
                source_username = source.get("username") or ""
                source_secret = source.get("secret") or ""
                relay_store = getattr(server, "store", None)
                if relay_store is not None and hasattr(relay_store, "update_source_sync"):
                    relay_store.update_source_sync(source_id, "OK", "")
            except Exception:
                error = "source lookup failed"
                relay_store = getattr(server, "store", None)
                if relay_store is not None and hasattr(relay_store, "update_source_sync"):
                    relay_store.update_source_sync(source_id, "FAILED", error)
                LOG.warning("source lookup failed for %s", source_id)
        app = str(item.get("app", "unknown"))
        version = str(item.get("version", "unknown"))
        for arch, source_url in variants:
            resolved_arch = arch if arch in {"amd64", "arm64"} else "generic"
            if arch and arch not in {"amd64", "arm64"}:
                if arch != "generic":
                    LOG.warning("ignoring unsupported package architecture %s", arch)
                    continue
            direct_legacy = urllib.parse.urlsplit(str(source_url)).path.lower().endswith((".tar", ".tar.gz", ".tgz"))
            target = (server.package_root / app / f"{version}.tar") if direct_legacy and resolved_arch == "generic" else (server.package_root / app / version / (f"{resolved_arch}.tar" if resolved_arch != "generic" else "generic.tar"))
            if target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".part")
            headers = {}
            if source_auth_type == "basic" and source_username:
                raw = f"{source_username}:{source_secret}".encode()
                headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
            elif source_auth_type == "bearer" and source_secret:
                headers["Authorization"] = "Bearer " + str(source_secret)
            elif config.get("source_bearer"):
                headers["Authorization"] = "Bearer " + str(config["source_bearer"])
            download_url = package_source_url(str(source_url), app, version, resolved_arch)
            parsed_download = urllib.parse.urlsplit(download_url)
            server_origin = urllib.parse.urlsplit(server.server_url)
            # The server sees request paths after its reverse proxy strips the
            # mount prefix (for example /publish). Sign against that bare path
            # so the download signature matches what the server verifies.
            server_prefix = server_origin.path.rstrip("/")
            relative_path = parsed_download.path
            if server_prefix and relative_path.startswith(server_prefix + "/"):
                relative_path = relative_path[len(server_prefix):]
            server_hosted_source = parsed_download.netloc == server_origin.netloc and relative_path.startswith("/download/") and (not config.get("source_id") or source_auth_type == "none")
            if server_hosted_source:
                # Server-hosted packages use the relay's registered token and
                # protocol-2 signature; the external source secret is not used.
                headers.update(signed_headers(relay_token, "GET", relative_path, server.relay_id, body=b""))
            server.sync_status = "PULLING"
            server.sync_package = f"{app} {version} {resolved_arch}"
            request = urllib.request.Request(download_url, headers=headers)
            try:
                with urllib.request.urlopen(request, timeout=60) as response, tmp.open("wb") as stream:
                    shutil.copyfileobj(response, stream)
                tmp.replace(target)
                LOG.info("cached package %s:%s:%s", app, version, resolved_arch)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise


def prune_relay_packages(server: RelayHTTPServer) -> dict:
    """Remove cached packages beyond the desired version plus two historical releases."""
    desired_by_app: dict[str, set[str]] = {}
    for item in getattr(server, "desired", []) or []:
        app = str(item.get("app") or "")
        version = str(item.get("version") or "")
        if app and version:
            desired_by_app.setdefault(app, set()).add(version)

    removed: list[str] = []
    root = Path(getattr(server, "package_root", ""))
    if not root.is_dir():
        return {"removed": removed}

    for app_dir in sorted(item for item in root.iterdir() if item.is_dir() and not item.name.startswith(".")):
        app = app_dir.name
        version_dirs: dict[str, Path] = {}
        legacy_files: dict[str, Path] = {}
        for entry in app_dir.iterdir():
            if entry.is_dir() and not entry.name.startswith("."):
                version_dirs[entry.name] = entry
            elif entry.is_file() and entry.name.endswith(".tar"):
                legacy_files[entry.name[:-4]] = entry

        ordered = sorted(set(version_dirs) | set(legacy_files), key=version_key, reverse=True)
        keep = set(desired_by_app.get(app, set()))
        for version in ordered:
            if len(keep) >= RETAINED_RELEASES:
                break
            keep.add(version)

        for version in ordered:
            if version in keep:
                continue
            target = version_dirs.get(version) or legacy_files.get(version)
            if target is None:
                continue
            try:
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink(missing_ok=True)
                removed.append(f"{app}:{version}")
                LOG.info("pruned relay package %s:%s", app, version)
            except OSError as exc:
                LOG.warning("relay package prune failed %s:%s: %s", app, version, exc)
    return {"removed": removed}



