from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
import random
import shlex
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional

from .constants import (
    APP_VERSION,
    CONTROL_APP,
    DEFAULT_TOKEN,
    EDGE_QUARANTINE_SECONDS,
    LOG,
    MAX_EDGE_FAILURES,
    MAX_EDGE_RETRY_BACKOFF_SECONDS,
    NODE_PROTOCOL_VERSION,
)
from .deployment import DeploymentManager
from .http_relay import (
    RelayHandler,
    RelayHTTPServer,
    relay_flush_loop,
    relay_package_sync_loop,
    relay_sync_loop,
)
from .http_server import ServerHandler
from .package_storage import build_package_storage
from .security import signed_headers
from .self_update import SelfUpdateState, SelfUpdater
from .store import Store
from .util import json_bytes, now_ms

def post_json(url: str, token: str, payload: dict, timeout: int = 10, node_id: str = "", signed: bool = True, sign_path: Optional[str] = None) -> dict:
    path = urllib.parse.urlsplit(url).path if sign_path is None else sign_path
    body = json_bytes(payload)
    headers = signed_headers(token, "POST", path, node_id, body=body) if signed else {"Authorization": f"Bearer {token}"}
    headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def run_server(args: argparse.Namespace) -> None:
    store = Store(args.db)
    httpd = http.server.ThreadingHTTPServer((args.host, args.port), ServerHandler)
    httpd.daemon_threads = True
    httpd.timeout = 30
    httpd.store = store
    httpd.auth_token = args.token
    httpd.retention_days = args.retention_days
    httpd.register_token = getattr(args, "register_token", None)
    httpd.secret_key = args.secret_key
    httpd.download_root = args.files
    httpd.package_storage = build_package_storage(args.files)
    httpd.download_auth = "none" if args.public_download else "token"
    httpd.metrics_public = bool(args.metrics_public)
    httpd.relay_batch_concurrency = max(1, int(args.relay_max_concurrency))
    httpd.relay_batch_rate = max(1, int(args.relay_max_rate))
    httpd.relay_batch_limiters = {}
    httpd.relay_batch_limiters_lock = threading.Lock()
    httpd.metrics = defaultdict(int)
    if args.token == DEFAULT_TOKEN or args.secret_key in {"change-this-secret", "replace-with-a-long-random-key"}:
        LOG.warning("insecure default token/secret configured; /readyz will remain unhealthy")
    if not httpd.register_token or httpd.register_token == args.token:
        LOG.warning("no dedicated relay register token configured; relays sharing EZ_PULL_TOKEN keep full server privileges (set EZ_PULL_REGISTER_TOKEN)")
    stop_maintenance = threading.Event()
    def maintenance_loop() -> None:
        while not stop_maintenance.wait(60):
            try:
                store.maintenance_once(args.retention_days)
            except Exception:
                LOG.exception("server maintenance failed")
    maintenance = threading.Thread(target=maintenance_loop, name="ez-pull-maintenance", daemon=True)
    maintenance.start()
    LOG.info("server listening on %s:%s", args.host, args.port)
    try:
        httpd.serve_forever()
    finally:
        stop_maintenance.set()
        try:
            store.checkpoint()
        except Exception:
            LOG.exception("database checkpoint failed")
        httpd.server_close()
        store.close()


def run_relay(args: argparse.Namespace) -> None:
    store = Store(args.db)
    relay_id = args.id or str(uuid.uuid4())
    server_token = args.server_token or args.token
    relay_token = args.relay_token or args.token
    if server_token == args.token:
        LOG.warning("relay enrollment token equals --token; set a dedicated EZ_PULL_REGISTER_TOKEN so the relay never holds the server admin token")
    httpd = RelayHTTPServer((args.host, args.port), RelayHandler, relay_id, relay_token, store, args.server, args.packages, server_token=server_token, relay_token=relay_token)
    try:
        result = post_json(
            args.server.rstrip("/") + "/api/v1/register/relay",
            server_token,
            {"id": relay_id, "name": args.name or relay_id, "base_url": args.public_url or "", "role": "relay", "relay_token": relay_token, "protocol_version": NODE_PROTOCOL_VERSION},
            node_id=relay_id,
            sign_path="/api/v1/register/relay",
        )
        LOG.info("registered relay %s", result)
    except Exception as exc:
        LOG.warning("relay registration deferred: %s", exc)
    threading.Thread(target=relay_flush_loop, args=(httpd,), daemon=True).start()
    threading.Thread(target=relay_sync_loop, args=(httpd,), daemon=True).start()
    threading.Thread(target=relay_package_sync_loop, args=(httpd,), daemon=True).start()
    LOG.info("relay %s listening on %s:%s", relay_id, args.host, args.port)
    try:
        httpd.serve_forever()
    finally:
        httpd._stop.set()
        httpd.server_close()
        store.close()


def _edge_env_file(manager: DeploymentManager, configured: Optional[str] = None) -> tuple[Path, Path]:
    """Resolve the host .env file used by edge.env.read/update commands."""
    current = manager._read_current()
    if not current:
        raise RuntimeError("no active release")
    current_dir = Path(current).resolve()
    root = manager.root.resolve()
    if os.path.commonpath([str(root), str(current_dir)]) != str(root) or not current_dir.is_dir():
        raise RuntimeError("active release is outside edge data root")
    configured_value = (
        configured
        or os.environ.get("EZ_PULL_EDGE_ENV_FILE")
        or ""
    ).strip()
    if configured_value:
        env_path = Path(configured_value).expanduser()
        if not env_path.is_absolute():
            env_path = current_dir / env_path
    else:
        env_path = current_dir / ".env"
    env_path = env_path.resolve()
    if not env_path.is_absolute() or env_path.is_dir():
        raise RuntimeError("invalid .env path")
    return current_dir, env_path


def edge_env_snapshot(manager: DeploymentManager, env_file: Optional[str] = None) -> tuple[str, str]:
    """Return the active release .env content and its sha256, or empty values."""
    try:
        _, env_path = _edge_env_file(manager, env_file)
        content = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    except Exception as exc:
        LOG.debug("edge env snapshot skipped: %s", exc)
        return "", ""
    return content, hashlib.sha256(content.encode("utf-8")).hexdigest()


def apply_edge_command(manager: DeploymentManager, command: dict, env_file: Optional[str] = None) -> dict:
    """Apply a safe edge-side command against the active Compose release."""
    name = str(command.get("command") or "")
    payload = command.get("payload") or {}
    current_dir, env_path = _edge_env_file(manager, env_file)
    if name == "edge.env.read":
        return {"status": "OK", "env_content": env_path.read_text(encoding="utf-8") if env_path.exists() else ""}
    if name != "edge.env.update":
        raise RuntimeError(f"unsupported edge command: {name}")
    content = str(payload.get("content") or "")
    if "\x00" in content or len(content.encode("utf-8")) > 65536:
        raise RuntimeError("invalid .env content")
    previous_content = env_path.read_text(encoding="utf-8") if env_path.exists() else None
    previous_mode = env_path.stat().st_mode & 0o777 if env_path.exists() else 0o600
    env_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = env_path.parent / f".{env_path.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        temporary.write_text(content, encoding="utf-8", newline="\n")
        temporary.chmod(previous_mode)
        temporary.replace(env_path)
    finally:
        temporary.unlink(missing_ok=True)
    result: dict[str, Any] = {"status": "OK", "env_updated": True, "restart": False}
    if payload.get("restart", True):
        compose = current_dir / "compose.yaml"
        if not compose.is_file():
            raise RuntimeError("active release missing compose.yaml")
        try:
            process = manager.runner.run(manager._compose_args(compose, "up", "-d", "--force-recreate"), current_dir, timeout=120)
            if process.returncode != 0:
                raise RuntimeError(process.stderr.strip() or "compose restart failed")
            deadline = time.time() + manager.health_timeout
            while time.time() < deadline:
                health = manager.runner.run(manager._compose_args(compose, "ps", "--format", "json"), current_dir, timeout=30)
                if health.returncode == 0 and manager._healthy(health.stdout):
                    break
                time.sleep(2)
            else:
                raise RuntimeError("health check timeout after .env update")
            result.update({"restart": True})
        except Exception:
            rollback = env_path.parent / f".{env_path.name}.{uuid.uuid4().hex[:8]}.rollback"
            if previous_content is None:
                env_path.unlink(missing_ok=True)
            else:
                rollback.write_text(previous_content, encoding="utf-8", newline="\n")
                rollback.chmod(previous_mode)
                rollback.replace(env_path)
            raise
    result["env_content"] = content
    return result



def _download_package(package_url: str, token: str, destination: Path, timeout: int = 600) -> None:
    """Download to a temp file, verify length, then atomically move into place."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    try:
        request = urllib.request.Request(package_url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            headers = getattr(response, "headers", None)
            expected = headers.get("Content-Length") if headers is not None else None
            with partial.open("wb") as stream:
                shutil.copyfileobj(response, stream)
        if expected and partial.stat().st_size != int(expected):
            raise RuntimeError(f"incomplete download: {partial.stat().st_size} of {expected} bytes")
        os.replace(partial, destination)
    except Exception:
        partial.unlink(missing_ok=True)
        raise


def _archive_complete(path: Path) -> bool:
    """Return True when ``path`` is a complete, readable tar archive."""
    try:
        with tarfile.open(path, "r:*") as archive:
            for member in archive:
                stream = archive.extractfile(member)
                if stream is None:
                    continue
                while stream.read(1 << 20):
                    pass
        return True
    except Exception:
        return False


def _edge_self_update(updater: SelfUpdater, item: dict, active_relay: str, args: argparse.Namespace) -> None:
    """Download and apply a control-program release on an edge node."""
    version = str(item["version"])
    if not updater.should_apply(item):
        return
    control_app = str(item.get("app") or CONTROL_APP)
    package_path = Path(args.data) / "packages" / f"{control_app}-{version}-control.tar"
    try:
        if not _archive_complete(package_path):
            package_url = active_relay + f"/relay/v1/packages/{urllib.parse.quote(control_app)}/{urllib.parse.quote(version)}/{urllib.parse.quote(args.arch)}.tar"
            LOG.info("downloading control update version=%s relay=%s", version, active_relay)
            _download_package(package_url, args.token, package_path)
            LOG.info("control update downloaded version=%s path=%s", version, package_path)
        LOG.info("applying control update version=%s current=%s", version, APP_VERSION)
        updater.update(package_path, version)
    except urllib.error.URLError as exc:
        LOG.warning("edge control update download deferred version=%s: %s", version, exc)
    except RuntimeError as exc:
        LOG.warning("edge control update failed version=%s: %s", version, exc)


EDGE_DATA_CANDIDATES = (
    "/opt/ez-pull/data/edge",
    "/var/lib/ez-pull/edge",
)
EDGE_SERVICE_ENV_CANDIDATES = (
    "/etc/ez-pull-edge.env",
)


def default_edge_data_root() -> str:
    """Pick the most likely edge data root for a standalone service command."""
    for name in ("EZ_PULL_EDGE_DATA",):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    for candidate in EDGE_DATA_CANDIDATES:
        root = Path(candidate)
        if (root / "releases").is_dir() or (root / "current").exists() or (root / "current.txt").exists():
            return candidate
    return EDGE_DATA_CANDIDATES[-1]


def default_edge_service_env_file() -> Optional[str]:
    """Pick the systemd EnvironmentFile that supplies Compose interpolation values."""
    configured = (os.environ.get("EZ_PULL_SERVICE_ENV_FILE") or "").strip()
    if configured:
        return configured
    for candidate in EDGE_SERVICE_ENV_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


def _load_service_env(path: Optional[str]) -> None:
    """Load KEY=VALUE pairs from a systemd env file without overriding the shell."""
    if not path:
        return
    env_path = Path(path).expanduser()
    if not env_path.is_file():
        raise RuntimeError(f"service env file not found: {env_path}")
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if not key or not (key[0].isalpha() or key[0] == "_"):
            continue
        if not all(char.isalnum() or char == "_" for char in key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def run_edge_service(args: argparse.Namespace) -> None:
    """Start, stop, restart, or inspect the active edge release's containers."""
    _load_service_env(getattr(args, "env_file", None))
    manager = DeploymentManager(args.data, health_timeout=getattr(args, "health_timeout", 120))
    action = args.service_cmd
    if action == "status":
        result = manager.status_active()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if action == "stop":
        result = manager.stop_active()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result.get("status") not in {"STOPPED", "NO_ACTIVE"}:
            raise SystemExit(1)
        return
    if action == "restart":
        stopped = manager.stop_active()
        result = {"stop": stopped, **manager.up_active()}
    else:
        result = manager.up_active()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("status") != "UP":
        raise SystemExit(1)


def run_edge(args: argparse.Namespace) -> None:
    edge_id = args.id or str(uuid.uuid4())
    relay_urls = [item.strip().rstrip("/") for item in args.relay.split(",") if item.strip()]
    if not relay_urls:
        raise ValueError("at least one relay is required")
    payload = {"id": edge_id, "name": args.name or edge_id, "arch": args.arch, "role": "edge", "protocol_version": NODE_PROTOCOL_VERSION}
    active_relay = relay_urls[0]
    for candidate in relay_urls:
        try:
            result = post_json(candidate + "/relay/v1/register", args.token, payload, node_id=edge_id, signed=False)
            edge_id = result.get("id", edge_id)
            active_relay = candidate
            LOG.info("registered edge %s through %s", edge_id, candidate)
            break
        except Exception as exc:
            LOG.warning("edge registration deferred through %s: %s", candidate, exc)
    manager = DeploymentManager(args.data, health_timeout=args.health_timeout)
    self_update_state = SelfUpdateState(Path(args.data) / "self-update.json")
    self_updater = SelfUpdater(self_update_state)
    current_pointer = manager._read_current()
    current_version: Optional[str] = Path(current_pointer).name if current_pointer else None
    retry_after: dict[str, float] = {}
    failure_counts: dict[str, int] = {}
    edge_status = "ONLINE"
    env_upload_interval = getattr(args, "env_upload_interval", 0.0)
    last_env_hash: Optional[str] = None
    last_env_upload_at = 0.0
    business_desired: list[dict] = []

    def report_edge_status(status: str) -> None:
        payload = {
            "current_version": current_version,
            "target_version": business_desired[0]["version"] if business_desired else None,
            "status": status,
            "events": [],
            "command_results": [],
            "reported_at": now_ms(),
        }
        try:
            post_json(active_relay + f"/relay/v1/edges/{edge_id}/telemetry", args.token, payload, node_id=edge_id, signed=False)
        except Exception as exc:
            LOG.warning("edge status report deferred status=%s: %s", status, exc)

    while True:
        try:
            desired = None
            last_error = None
            commands = []
            ordered = [active_relay] + [candidate for candidate in relay_urls if candidate != active_relay]
            for candidate in ordered:
                try:
                    path = "/relay/v1/desired"
                    req = urllib.request.Request(candidate + path, headers={"Authorization": f"Bearer {args.token}"})
                    with urllib.request.urlopen(req, timeout=10) as response:
                        desired = json.loads(response.read().decode("utf-8")).get("desired", [])
                    active_relay = candidate
                    try:
                        command_path = "/relay/v1/commands"
                        command_request = urllib.request.Request(candidate + command_path, headers={"Authorization": f"Bearer {args.token}"})
                        with urllib.request.urlopen(command_request, timeout=10) as response:
                            commands = json.loads(response.read().decode("utf-8")).get("commands", [])
                    except Exception as exc:
                        LOG.warning("edge command poll deferred: %s", exc)
                    break
                except Exception as exc:
                    last_error = exc
            if desired is None:
                raise last_error or RuntimeError("all relays unavailable")
            business_desired = [item for item in desired if item.get("app") != CONTROL_APP]
            events = []
            command_results = []
            telemetry_env = None
            for command in commands:
                if command.get("edge_id") not in {None, edge_id}:
                    continue
                command_id = str(command.get("id") or "")
                if not command_id:
                    continue
                try:
                    command_result = apply_edge_command(manager, command, env_file=args.env_file)
                    command_status = "ACKED"
                except Exception as exc:
                    command_result = {"status": "FAILED", "error": str(exc)[:1000]}
                    command_status = "FAILED"
                    LOG.warning("edge command failed id=%s command=%s: %s", command_id, command.get("command"), exc)
                command_results.append({"command_id": command_id, "status": command_status, "result": command_result})
                if command_result.get("env_content") is not None:
                    telemetry_env = str(command_result.get("env_content") or "")
                events.append({"type": "command_" + command_status.lower(), "payload": {"command_id": command_id, "command": command.get("command"), **command_result}})
                try:
                    post_json(active_relay + f"/relay/v1/edges/{edge_id}/command-ack", args.token, {"command_id": command_id, "status": command_status, "result": command_result}, node_id=edge_id, signed=False)
                except Exception as exc:
                    LOG.warning("edge command acknowledgement deferred id=%s: %s", command_id, exc)
            for item in desired:
                # The edge always downloads through its relay-local package API.
                if item.get("app") and item.get("version"):
                    if item.get("app") == CONTROL_APP:
                        _edge_self_update(self_updater, item, active_relay, args)
                        continue
                    if current_version == str(item["version"]):
                        continue
                    retry_key = f"{item['app']}:{item['version']}"
                    if time.time() < retry_after.get(retry_key, 0):
                        continue
                    package_path = Path(args.data) / "packages" / f"{item['app']}-{item['version']}-{args.arch}.tar"
                    if not _archive_complete(package_path):
                        edge_status = "PULLING"
                        report_edge_status("PULLING")
                        package_url = active_relay + f"/relay/v1/packages/{urllib.parse.quote(str(item['app']))}/{urllib.parse.quote(str(item['version']))}/{urllib.parse.quote(args.arch)}.tar"
                        LOG.info("downloading package app=%s version=%s arch=%s relay=%s", item["app"], item["version"], args.arch, active_relay)
                        _download_package(package_url, args.token, package_path)
                        LOG.info("package downloaded app=%s version=%s path=%s", item["app"], item["version"], package_path)
                        edge_status = "APPLYING"
                        report_edge_status("APPLYING")
                    LOG.info("deployment started app=%s version=%s current=%s", item["app"], item["version"], current_version or "none")
                    result = manager.deploy(str(package_path), item["version"], item.get("config"))
                    LOG.info("deployment finished app=%s version=%s status=%s previous=%s error=%s", item["app"], item["version"], result.get("status"), result.get("previous") or "none", result.get("error") or "none")
                    events.append({"type": "deployment_" + result["status"].lower(), "payload": result})
                    if result.get("status") == "ACTIVE":
                        current_version = item["version"]
                        retry_after.pop(retry_key, None)
                        failure_counts.pop(retry_key, None)
                        edge_status = "ONLINE"
                    else:
                        edge_status = "DEGRADED"
                        failures = failure_counts.get(retry_key, 0) + 1
                        failure_counts[retry_key] = failures
                        if failures >= MAX_EDGE_FAILURES:
                            retry_after[retry_key] = time.time() + EDGE_QUARANTINE_SECONDS
                        else:
                            backoff = min(args.retry_interval * (2 ** (failures - 1)), MAX_EDGE_RETRY_BACKOFF_SECONDS)
                            retry_after[retry_key] = time.time() + backoff
            try:
                manager.prune_releases()
            except Exception as exc:
                LOG.warning("edge release prune deferred: %s", exc)
            if env_upload_interval > 0:
                env_content, env_hash = edge_env_snapshot(manager, args.env_file)
                if env_hash:
                    due = time.monotonic() - last_env_upload_at >= env_upload_interval
                    if env_hash != last_env_hash or due:
                        telemetry_env = env_content
                        last_env_upload_at = time.monotonic()
                    last_env_hash = env_hash
            telemetry = {"current_version": current_version, "target_version": business_desired[0]["version"] if business_desired else None, "status": edge_status, "events": events, "command_results": command_results, "reported_at": now_ms()}
            if telemetry_env is not None:
                telemetry["env_content"] = telemetry_env
            delivered = False
            for candidate in [active_relay] + [item for item in relay_urls if item != active_relay]:
                try:
                    post_json(candidate + f"/relay/v1/edges/{edge_id}/telemetry", args.token, telemetry, node_id=edge_id, signed=False)
                    active_relay = candidate
                    delivered = True
                    break
                except Exception as exc:
                    LOG.warning("telemetry deferred through %s: %s", candidate, exc)
            if not delivered:
                raise RuntimeError("all relays unavailable for telemetry")
        except Exception as exc:
            LOG.warning("edge poll deferred: %s", exc)
        sleep_for = max(5.0, args.interval + random.uniform(-args.jitter, args.jitter))
        time.sleep(sleep_for)
