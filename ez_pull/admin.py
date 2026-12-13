from __future__ import annotations

import http.client
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional

from .util import json_bytes

def _admin_request(server: str, token: str, method: str, path: str, payload=None, content_type: str = "application/json", timeout: int = 60):
    url = server.rstrip("/") + path
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    data = None
    if payload is not None:
        if isinstance(payload, dict):
            data = json_bytes(payload)
            headers["Content-Type"] = "application/json"
        elif isinstance(payload, str):
            data = payload.encode("utf-8")
            headers["Content-Type"] = content_type
        else:
            data = payload
            headers["Content-Type"] = content_type
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            raw = response.read()
            response_type = response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read()
        response_type = (exc.headers or {}).get("Content-Type", "")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"error: cannot reach {url}: {getattr(exc, 'reason', exc)}", file=sys.stderr)
        raise SystemExit(1) from None
    return status, _admin_decode(raw, response_type), raw


def _admin_decode(raw: bytes, content_type: str):
    if not raw:
        return None
    text = raw.decode("utf-8", "replace")
    if "application/json" in content_type or text.lstrip().startswith(("{", "[")):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    return text


def _admin_emit(status: int, parsed, raw: bytes, quiet: bool = False) -> None:
    if status >= 400:
        message = ""
        if isinstance(parsed, dict):
            message = str(parsed.get("error") or parsed)
        elif isinstance(parsed, str):
            message = parsed
        print(f"error: {message or f'HTTP {status}'}", file=sys.stderr)
        raise SystemExit(1)
    if quiet:
        return
    if isinstance(parsed, (dict, list)):
        print(json.dumps(parsed, ensure_ascii=False, indent=2))
    elif isinstance(parsed, str):
        print(parsed)
    elif raw:
        print(raw.decode("utf-8", "replace"))


def _admin_query(**params: Any) -> str:
    pairs = [(str(key), str(value)) for key, value in params.items() if value is not None and value != ""]
    return ("?" + urllib.parse.urlencode(pairs)) if pairs else ""


def _admin_list(value: str) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def _admin_json_object(value: Optional[str]) -> dict:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"invalid JSON for --config: {exc}") from None
    if not isinstance(parsed, dict):
        raise SystemExit("--config must be a JSON object")
    return parsed


def _admin_upload(server: str, token: str, app: str, version: str, arch: str, file_path: str):
    parsed_url = urllib.parse.urlsplit(server)
    boundary = "----ezpull" + uuid.uuid4().hex
    path = Path(file_path)
    safe_filename = path.name.encode("ascii", "ignore").decode("ascii") or "package.tar"
    file_size = path.stat().st_size
    prelude = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"app\"\r\n\r\n{app}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"version\"\r\n\r\n{version}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"arch\"\r\n\r\n{arch}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{safe_filename}\"\r\n"
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8")
    epilogue = f"\r\n--{boundary}--\r\n".encode("utf-8")
    scheme = (parsed_url.scheme or "http").lower()
    host = parsed_url.hostname or "127.0.0.1"
    port = parsed_url.port or (443 if scheme == "https" else 80)
    connection = http.client.HTTPSConnection(host, port, timeout=600) if scheme == "https" else http.client.HTTPConnection(host, port, timeout=600)
    target = parsed_url.path.rstrip("/") + "/api/v1/packages/upload"
    if parsed_url.query:
        target += "?" + parsed_url.query
    try:
        connection.putrequest("POST", target, skip_accept_encoding=True)
        connection.putheader("Authorization", f"Bearer {token}")
        connection.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        connection.putheader("Content-Length", str(len(prelude) + file_size + len(epilogue)))
        connection.putheader("Accept", "application/json")
        connection.endheaders()
        connection.send(prelude)
        with open(file_path, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                connection.send(chunk)
        connection.send(epilogue)
        response = connection.getresponse()
        status = response.status
        raw = response.read()
        response_type = response.getheader("Content-Type", "")
    except (OSError, TimeoutError, http.client.HTTPException) as exc:
        print(f"error: upload failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        connection.close()
    return status, _admin_decode(raw, response_type), raw


def _admin_download(server: str, token: str, path: str, output: Optional[str]) -> None:
    url = server.rstrip("/") + "/download/" + path.lstrip("/")
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        response = urllib.request.urlopen(request, timeout=300)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        print(f"error: HTTP {exc.code} {body}".strip(), file=sys.stderr)
        raise SystemExit(1) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"error: cannot reach {url}: {getattr(exc, 'reason', exc)}", file=sys.stderr)
        raise SystemExit(1) from None
    destination = open(output, "wb") if output else sys.stdout.buffer
    try:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            destination.write(chunk)
    finally:
        if output:
            destination.close()


def run_admin(args: argparse.Namespace) -> None:
    server = args.server.rstrip("/")
    token = args.token
    quiet = bool(getattr(args, "quiet", False))
    action = getattr(args, "action", None)

    def call(method: str, path: str, payload=None, timeout: int = 60):
        return _admin_request(server, token, method, path, payload=payload, timeout=timeout)

    if action == "status":
        health_status, health, _ = call("GET", "/healthz")
        ready_status, ready, _ = call("GET", "/readyz")
        print(json.dumps({"server": server, "health": health, "health_status": health_status, "ready": ready, "ready_status": ready_status}, ensure_ascii=False, indent=2))
        return
    if action == "capabilities":
        status, parsed, raw = call("GET", "/api/v1/capabilities")
        return _admin_emit(status, parsed, raw, quiet)
    if action == "metrics":
        status, parsed, raw = call("GET", "/metrics")
        return _admin_emit(status, parsed, raw, quiet)
    if action == "relay.list":
        status, parsed, raw = call("GET", "/api/v1/relays")
        return _admin_emit(status, parsed, raw, quiet)
    if action == "relay.show":
        status, parsed, raw = call("GET", "/api/v1/relays/" + urllib.parse.quote(args.id, safe=""))
        return _admin_emit(status, parsed, raw, quiet)
    if action == "relay.desired":
        status, parsed, raw = call("GET", "/api/v1/relays/" + urllib.parse.quote(args.id, safe="") + "/desired")
        return _admin_emit(status, parsed, raw, quiet)
    if action == "relay.group":
        payload = {"group_id": args.group_id or None}
        status, parsed, raw = call("POST", "/api/v1/relays/" + urllib.parse.quote(args.id, safe="") + "/group", payload)
        return _admin_emit(status, parsed, raw, quiet)
    if action == "relay.commands":
        status, parsed, raw = call("GET", "/api/v1/relays/" + urllib.parse.quote(args.id, safe="") + "/commands")
        return _admin_emit(status, parsed, raw, quiet)
    if action == "relay.delete":
        status, parsed, raw = call("POST", "/api/v1/relays/" + urllib.parse.quote(args.id, safe="") + "/delete", {})
        return _admin_emit(status, parsed, raw, quiet)
    if action == "relay.purge_offline":
        status, parsed, raw = call("POST", "/api/v1/relays/offline/delete", {})
        return _admin_emit(status, parsed, raw, quiet)
    if action == "command.show":
        status, parsed, raw = call("GET", "/api/v1/commands/" + urllib.parse.quote(args.id, safe=""))
        return _admin_emit(status, parsed, raw, quiet)
    if action == "edge.list":
        status, parsed, raw = call("GET", "/api/v1/edges")
        return _admin_emit(status, parsed, raw, quiet)
    if action == "edge.show":
        status, parsed, raw = call("GET", "/api/v1/edges/" + urllib.parse.quote(args.id, safe=""))
        return _admin_emit(status, parsed, raw, quiet)
    if action == "edge.env.get":
        status, parsed, raw = call("GET", "/api/v1/edges/" + urllib.parse.quote(args.id, safe="") + "/env")
        return _admin_emit(status, parsed, raw, quiet)
    if action == "edge.env.set":
        if args.file:
            content = Path(args.file).read_text(encoding="utf-8")
        elif args.content is not None:
            content = args.content
        else:
            raise SystemExit("pass --file FILE or --content TEXT")
        status, parsed, raw = call("POST", "/api/v1/edges/" + urllib.parse.quote(args.id, safe="") + "/env", {"content": content})
        return _admin_emit(status, parsed, raw, quiet)
    if action == "edge.delete":
        status, parsed, raw = call("POST", "/api/v1/edges/" + urllib.parse.quote(args.id, safe="") + "/delete", {})
        return _admin_emit(status, parsed, raw, quiet)
    if action == "edge.purge_offline":
        status, parsed, raw = call("POST", "/api/v1/edges/offline/delete", {})
        return _admin_emit(status, parsed, raw, quiet)
    if action == "group.list":
        status, parsed, raw = call("GET", "/api/v1/relay-groups")
        return _admin_emit(status, parsed, raw, quiet)
    if action == "group.upsert":
        payload = {
            "id": args.id or None,
            "name": args.name,
            "description": args.description,
            "pull_mode": args.pull_mode,
            "min_version": args.min_version,
            "max_version": args.max_version,
            "source_ids": _admin_list(args.sources),
        }
        status, parsed, raw = call("POST", "/api/v1/relay-groups", payload)
        return _admin_emit(status, parsed, raw, quiet)
    if action == "group.delete":
        status, parsed, raw = call("POST", "/api/v1/relay-groups/" + urllib.parse.quote(args.id, safe="") + "/delete", {})
        return _admin_emit(status, parsed, raw, quiet)
    if action == "group.policy.list":
        status, parsed, raw = call("GET", "/api/v1/relay-groups/" + urllib.parse.quote(args.id, safe="") + "/policies")
        return _admin_emit(status, parsed, raw, quiet)
    if action == "group.policy.upsert":
        payload = {
            "app": args.app,
            "pull_mode": args.pull_mode,
            "min_version": args.min_version,
            "max_version": args.max_version,
            "source_ids": _admin_list(args.sources),
        }
        status, parsed, raw = call("POST", "/api/v1/relay-groups/" + urllib.parse.quote(args.id, safe="") + "/policies", payload)
        return _admin_emit(status, parsed, raw, quiet)
    if action == "group.policy.delete":
        status, parsed, raw = call("POST", "/api/v1/relay-groups/" + urllib.parse.quote(args.id, safe="") + "/policies/delete", {"app": args.app})
        return _admin_emit(status, parsed, raw, quiet)
    if action == "target.list":
        status, parsed, raw = call("GET", "/api/v1/targeted-releases")
        return _admin_emit(status, parsed, raw, quiet)
    if action == "target.upsert":
        payload = {
            "id": args.id or None,
            "app": args.app,
            "version": args.version,
            "group_ids": _admin_list(args.groups),
            "config": _admin_json_object(args.config),
        }
        status, parsed, raw = call("POST", "/api/v1/targeted-releases", payload)
        return _admin_emit(status, parsed, raw, quiet)
    if action == "target.delete":
        status, parsed, raw = call("POST", "/api/v1/targeted-releases/" + urllib.parse.quote(args.id, safe="") + "/delete", {})
        return _admin_emit(status, parsed, raw, quiet)
    if action == "package.list":
        status, parsed, raw = call("GET", "/api/v1/packages" + _admin_query(app=args.app, version=args.version))
        return _admin_emit(status, parsed, raw, quiet)
    if action == "package.upload":
        status, parsed, raw = _admin_upload(server, token, args.app, args.version, args.arch, args.file)
        return _admin_emit(status, parsed, raw, quiet)
    if action == "package.delete":
        path = "/api/v1/packages/" + urllib.parse.quote(args.app, safe="") + "/" + urllib.parse.quote(args.version, safe="") + "/delete"
        status, parsed, raw = call("POST", path, {})
        return _admin_emit(status, parsed, raw, quiet)
    if action == "audit.list":
        status, parsed, raw = call("GET", "/api/v1/audit" + _admin_query(limit=args.limit, created_before=args.before, created_after=args.after))
        return _admin_emit(status, parsed, raw, quiet)
    if action == "deployment.list":
        status, parsed, raw = call("GET", "/api/v1/deployments" + _admin_query(edge_id=args.edge, relay_id=args.relay, limit=args.limit, created_before=args.before, created_after=args.after))
        return _admin_emit(status, parsed, raw, quiet)
    if action == "download.list":
        directory = args.path.strip("/")
        request_path = "/download/" + (directory + "/" if directory else "")
        status, parsed, raw = call("GET", request_path)
        return _admin_emit(status, parsed, raw, quiet)
    if action == "download.get":
        _admin_download(server, token, args.path, args.output)
        return
    if action == "source.list":
        status, parsed, raw = call("GET", "/api/v1/sources")
        return _admin_emit(status, parsed, raw, quiet)
    if action == "source.test":
        status, parsed, raw = call("GET", "/api/v1/sources/" + urllib.parse.quote(args.id, safe="") + "/test")
        return _admin_emit(status, parsed, raw, quiet)
    if action == "source.delete":
        status, parsed, raw = call("POST", "/api/v1/sources/" + urllib.parse.quote(args.id, safe="") + "/delete", {})
        return _admin_emit(status, parsed, raw, quiet)
    raise SystemExit(f"unknown admin action: {action}")



