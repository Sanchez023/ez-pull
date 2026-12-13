from __future__ import annotations

import argparse
import logging
import os
import threading
from pathlib import Path
from typing import Iterable, Optional

from .admin import run_admin
from .commands import (
    default_edge_data_root,
    default_edge_service_env_file,
    run_edge,
    run_edge_service,
    run_relay,
    run_server,
)
from .constants import (
    DEFAULT_RELAY_BATCH_CONCURRENCY,
    DEFAULT_TOKEN,
    PULL_MODES,
)
from .self_update import (
    SelfUpdateState,
    _commit_self_update_after_grace,
    handle_self_update_startup,
)
from .util import _as_float

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ez Pull distributed Docker deployment")
    parser.add_argument("--log-level", default="INFO")
    sub = parser.add_subparsers(dest="role", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--host", default="0.0.0.0")
        p.add_argument("--port", type=int, default=8080)
        p.add_argument("--token", default=os.environ.get("EZ_PULL_TOKEN", DEFAULT_TOKEN))

    p = sub.add_parser("server")
    common(p)
    p.add_argument("--db", default=os.environ.get("EZ_PULL_DB", "/var/lib/ez-pull/server.db"), help="SQLite file path or postgresql:// DSN")
    p.add_argument("--secret-key", default=os.environ.get("EZ_PULL_SECRET_KEY", "change-this-secret"))
    p.add_argument("--files", default="/var/lib/ez-pull/files", help="static download root served at /download/")
    p.add_argument("--register-token", default=os.environ.get("EZ_PULL_REGISTER_TOKEN"), help="dedicated relay enrollment token accepted only by POST /api/v1/register/relay; keeps EZ_PULL_TOKEN out of relays")
    p.add_argument("--public-download", action="store_true", help="allow unauthenticated downloads")
    p.add_argument("--metrics-public", action="store_true", help="expose /metrics without authentication")
    p.add_argument("--relay-max-concurrency", type=int, default=DEFAULT_RELAY_BATCH_CONCURRENCY)
    p.add_argument("--relay-max-rate", type=int, default=120, help="maximum telemetry batches per relay per minute")
    p.add_argument("--retention-days", type=int, default=30)
    p.set_defaults(func=run_server)

    p = sub.add_parser("relay")
    common(p)
    p.add_argument("--server", required=True)
    p.add_argument("--server-token", default=os.environ.get("EZ_PULL_SERVER_TOKEN") or os.environ.get("EZ_PULL_REGISTER_TOKEN") or os.environ.get("EZ_PULL_TOKEN"), help="relay enrollment token used only for POST /api/v1/register/relay; defaults to EZ_PULL_SERVER_TOKEN/EZ_PULL_REGISTER_TOKEN/EZ_PULL_TOKEN or --token")
    p.add_argument("--relay-token", default=os.environ.get("EZ_PULL_RELAY_TOKEN"), help="token used by this relay when calling the service node; defaults to EZ_PULL_RELAY_TOKEN or --token")
    p.add_argument("--db", default=os.environ.get("EZ_PULL_DB", "/var/lib/ez-pull/relay.db"), help="SQLite file path or postgresql:// DSN")
    p.add_argument("--id")
    p.add_argument("--name")
    p.add_argument("--public-url")
    p.add_argument("--packages", default="/var/lib/ez-pull/packages")
    p.set_defaults(func=run_relay)

    p = sub.add_parser("edge")
    p.add_argument("--relay", required=True, help="comma-separated relay URLs in preferred order")
    p.add_argument("--token", default=os.environ.get("EZ_PULL_TOKEN", DEFAULT_TOKEN))
    p.add_argument("--id")
    p.add_argument("--name")
    p.add_argument("--arch", default="amd64", choices=["amd64", "arm64"])
    p.add_argument("--data", default="/var/lib/ez-pull/edge")
    p.add_argument("--env-file", default=os.environ.get("EZ_PULL_EDGE_ENV_FILE"), help="host .env file used by edge.env.read/update commands; defaults to EZ_PULL_EDGE_ENV_FILE")
    p.add_argument("--health-timeout", type=int, default=120, help="seconds to wait for Compose health checks")
    p.add_argument("--retry-interval", type=int, default=300, help="seconds before retrying a failed release")
    p.add_argument("--interval", type=float, default=60)
    p.add_argument("--jitter", type=float, default=10)
    p.add_argument("--env-upload-interval", type=float, default=_as_float(os.environ.get("EZ_PULL_ENV_UPLOAD_INTERVAL"), 300.0), help="seconds between automatic edge .env uploads; 0 disables")
    p.set_defaults(func=run_edge)

    p = sub.add_parser("service", help="start, stop, restart, or inspect the local edge release containers")
    service_sub = p.add_subparsers(dest="service_cmd", required=True)
    service_options = argparse.ArgumentParser(add_help=False)
    service_options.add_argument("--data", default=default_edge_data_root(), help="edge data root; defaults to EZ_PULL_EDGE_DATA or the detected install path")
    service_options.add_argument("--env-file", default=default_edge_service_env_file(), help="systemd EnvironmentFile used for Compose interpolation; defaults to /etc/ez-pull-edge.env")
    service_options.add_argument("--health-timeout", type=int, default=120, help="seconds to wait for Compose health checks")
    service_sub.add_parser("start", parents=[service_options], help="start or repair the active release containers")
    service_sub.add_parser("stop", parents=[service_options], help="stop the active release containers")
    service_sub.add_parser("restart", parents=[service_options], help="restart the active release containers")
    service_sub.add_parser("status", parents=[service_options], help="show active release version and container health")
    p.set_defaults(func=run_edge_service)

    p = sub.add_parser("admin", help="manage a running server through its HTTP API")
    p.add_argument("--server", default=os.environ.get("EZ_PULL_SERVER", "http://127.0.0.1:8080"), help="server base URL; defaults to EZ_PULL_SERVER")
    p.add_argument("--token", default=os.environ.get("EZ_PULL_TOKEN", DEFAULT_TOKEN), help="management Bearer token; defaults to EZ_PULL_TOKEN")
    p.add_argument("--quiet", action="store_true", help="suppress successful command output")
    admin_sub = p.add_subparsers(dest="admin_cmd", required=True)

    def leaf(parent, name: str, action: str, help_text: str):
        child = parent.add_parser(name, help=help_text)
        child.set_defaults(action=action)
        return child

    leaf(admin_sub, "status", "status", "show server health and readiness")
    leaf(admin_sub, "capabilities", "capabilities", "show node API and protocol versions")
    leaf(admin_sub, "metrics", "metrics", "show Prometheus metrics")

    command_p = admin_sub.add_parser("command", help="inspect edge commands")
    command_sub = command_p.add_subparsers(dest="command_cmd", required=True)
    cp = leaf(command_sub, "show", "command.show", "show one edge command's status"); cp.add_argument("id")

    relay_p = admin_sub.add_parser("relay", help="relay management")
    relay_sub = relay_p.add_subparsers(dest="relay_cmd", required=True)
    leaf(relay_sub, "list", "relay.list", "list relays")
    rp = leaf(relay_sub, "show", "relay.show", "show one relay"); rp.add_argument("id")
    rp = leaf(relay_sub, "desired", "relay.desired", "show a relay's computed desired releases"); rp.add_argument("id")
    rp = leaf(relay_sub, "group", "relay.group", "assign or clear a relay's group"); rp.add_argument("id"); rp.add_argument("--group-id", default=None)
    rp = leaf(relay_sub, "commands", "relay.commands", "list pending commands for a relay"); rp.add_argument("id")
    leaf(relay_sub, "purge-offline", "relay.purge_offline", "delete offline relays")
    rp = leaf(relay_sub, "delete", "relay.delete", "delete one relay"); rp.add_argument("id")

    edge_p = admin_sub.add_parser("edge", help="edge management")
    edge_sub = edge_p.add_subparsers(dest="edge_cmd", required=True)
    leaf(edge_sub, "list", "edge.list", "list edges")
    ep = leaf(edge_sub, "show", "edge.show", "show one edge"); ep.add_argument("id")
    env_p = edge_sub.add_parser("env", help="read or update an edge's .env")
    env_sub = env_p.add_subparsers(dest="env_cmd", required=True)
    ep = leaf(env_sub, "get", "edge.env.get", "read an edge's .env content"); ep.add_argument("id")
    ep = leaf(env_sub, "set", "edge.env.set", "update an edge's .env content"); ep.add_argument("id"); ep.add_argument("--file", default=None); ep.add_argument("--content", default=None)
    leaf(edge_sub, "purge-offline", "edge.purge_offline", "delete offline edges")
    ep = leaf(edge_sub, "delete", "edge.delete", "delete one edge"); ep.add_argument("id")

    group_p = admin_sub.add_parser("group", help="relay group management")
    group_sub = group_p.add_subparsers(dest="group_cmd", required=True)
    leaf(group_sub, "list", "group.list", "list relay groups")
    gp = leaf(group_sub, "upsert", "group.upsert", "create or update a relay group")
    gp.add_argument("--id", default=None); gp.add_argument("--name", required=True); gp.add_argument("--description", default="")
    gp.add_argument("--pull-mode", choices=sorted(PULL_MODES), default="latest")
    gp.add_argument("--min-version", default=None); gp.add_argument("--max-version", default=None); gp.add_argument("--sources", default="")
    gp = leaf(group_sub, "delete", "group.delete", "delete a relay group"); gp.add_argument("id")
    policy_p = group_sub.add_parser("policy", help="relay group app policies")
    policy_sub = policy_p.add_subparsers(dest="policy_cmd", required=True)
    gp = leaf(policy_sub, "list", "group.policy.list", "list a relay group's app policies"); gp.add_argument("id")
    gp = leaf(policy_sub, "upsert", "group.policy.upsert", "create or update a relay group app policy")
    gp.add_argument("id"); gp.add_argument("--app", required=True)
    gp.add_argument("--pull-mode", choices=sorted(PULL_MODES), default="latest")
    gp.add_argument("--min-version", default=None); gp.add_argument("--max-version", default=None); gp.add_argument("--sources", default="")
    gp = leaf(policy_sub, "delete", "group.policy.delete", "delete a relay group app policy"); gp.add_argument("id"); gp.add_argument("--app", required=True)

    target_p = admin_sub.add_parser("target", help="targeted release management")
    target_sub = target_p.add_subparsers(dest="target_cmd", required=True)
    leaf(target_sub, "list", "target.list", "list targeted releases")
    tp = leaf(target_sub, "upsert", "target.upsert", "create or update a targeted release")
    tp.add_argument("--id", default=None); tp.add_argument("--app", required=True); tp.add_argument("--version", required=True)
    tp.add_argument("--groups", default=""); tp.add_argument("--config", default=None)
    tp = leaf(target_sub, "delete", "target.delete", "delete a targeted release"); tp.add_argument("id")

    package_p = admin_sub.add_parser("package", help="hosted package management")
    package_sub = package_p.add_subparsers(dest="package_cmd", required=True)
    pp = leaf(package_sub, "list", "package.list", "list hosted package artifacts"); pp.add_argument("--app", default=None); pp.add_argument("--version", default=None)
    pp = leaf(package_sub, "upload", "package.upload", "upload a package archive")
    pp.add_argument("--app", required=True); pp.add_argument("--version", required=True)
    pp.add_argument("--arch", choices=["amd64", "arm64", "auto"], required=True); pp.add_argument("file")
    pp = leaf(package_sub, "delete", "package.delete", "delete an unpublished package release"); pp.add_argument("--app", required=True); pp.add_argument("--version", required=True)

    audit_p = admin_sub.add_parser("audit", help="audit events")
    audit_sub = audit_p.add_subparsers(dest="audit_cmd", required=True)
    ap = leaf(audit_sub, "list", "audit.list", "list audit events")
    ap.add_argument("--limit", type=int, default=None); ap.add_argument("--before", type=int, default=None); ap.add_argument("--after", type=int, default=None)

    deployment_p = admin_sub.add_parser("deployment", help="deployment events")
    deployment_sub = deployment_p.add_subparsers(dest="deployment_cmd", required=True)
    dp = leaf(deployment_sub, "list", "deployment.list", "list deployment events")
    dp.add_argument("--edge", default=None); dp.add_argument("--relay", default=None)
    dp.add_argument("--limit", type=int, default=None); dp.add_argument("--before", type=int, default=None); dp.add_argument("--after", type=int, default=None)

    download_p = admin_sub.add_parser("download", help="hosted file download")
    download_sub = download_p.add_subparsers(dest="download_cmd", required=True)
    dp = leaf(download_sub, "list", "download.list", "list the hosted download directory"); dp.add_argument("path", nargs="?", default="")
    dp = leaf(download_sub, "get", "download.get", "download a hosted file"); dp.add_argument("path"); dp.add_argument("--output", default=None)

    source_p = admin_sub.add_parser("source", help="package source management")
    source_sub = source_p.add_subparsers(dest="source_cmd", required=True)
    leaf(source_sub, "list", "source.list", "list package sources")
    sp = leaf(source_sub, "test", "source.test", "test a package source connection"); sp.add_argument("id")
    sp = leaf(source_sub, "delete", "source.delete", "delete a package source"); sp.add_argument("id")

    p.set_defaults(func=run_admin)

    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO), format="%(asctime)s %(levelname)s %(message)s")
    if args.role in {"edge", "relay"}:
        state_path = Path(args.data) / "self-update.json" if args.role == "edge" else Path(args.packages) / "self-update.json"
        self_update_state = SelfUpdateState(state_path)
        handle_self_update_startup(self_update_state)
        threading.Thread(target=_commit_self_update_after_grace, args=(self_update_state,), daemon=True).start()
    args.func(args)
    return 0



