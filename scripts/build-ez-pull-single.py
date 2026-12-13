#!/usr/bin/env python3
"""Build the single-file relay/edge control program from the ``ez-pull`` package.

The Server keeps the layered package (with PostgreSQL dependencies).
Relay and Edge run this generated ``ez_pull.py``, which uses only the Python
standard library so it can be dropped onto a bare Linux/ARM host and self-update
as one file.
"""

from __future__ import annotations

import argparse
import ast
import re
import textwrap
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "ez_pull"

STORE_METHODS = {
    "__init__",
    "backend",
    "_init_schema",
    "checkpoint",
    "health_check",
    "close",
    "update_source_sync",
    "put_snapshot",
    "put_event",
    "pending_snapshots",
    "mark_snapshots_delivered",
    "delete_events",
    "pending_events",
    "next_relay_event_seq",
    "update_edge_metadata",
}

# (filename, top-level names to drop, class -> methods to keep)
MODULES = [
    ("constants.py", set(), {}),
    ("util.py", set(), {}),
    ("security.py", {"protect_secret", "unprotect_secret"}, {}),
    (
        "package_io.py",
        {
            "normalize_arch",
            "_validate_checksum_text",
            "validate_package_archive",
            "detect_package_arch",
            "ParsedUpload",
            "parse_package_upload",
        },
        {},
    ),
    (
        "db.py",
        {
            "DBIntegrityError",
            "DBRow",
            "_pg_sql",
            "_pg_is_integrity_error",
            "_pg_connect",
            "_PGCursor",
            "PostgresDB",
        },
        {},
    ),
    ("store.py", set(), {"Store": STORE_METHODS}),
    ("auth.py", {"authorized", "current_user", "require_auth", "download_authorized"}, {"AuthMixin": {"token", "setup", "finish", "require_token", "send_json", "body"}}),
    ("self_update.py", set(), {}),
    ("deployment.py", set(), {}),
    ("http_relay.py", set(), {}),
    (
        "commands.py",
        {"run_server"},
        {},
    ),
]


def _filter_class(node: ast.ClassDef, keep: set[str]) -> ast.ClassDef:
    body: list[ast.stmt] = []
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if item.name in keep:
                body.append(item)
        elif isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant) and isinstance(item.value.value, str):
            body.append(item)
        elif isinstance(item, (ast.Assign, ast.AnnAssign)):
            body.append(item)
    return ast.ClassDef(
        name=node.name,
        bases=node.bases,
        keywords=node.keywords,
        body=body,
        decorator_list=node.decorator_list,
        type_params=getattr(node, "type_params", []),
    )


def _module_nodes(filename: str, exclude: set[str], keep_methods: dict[str, set[str]]) -> tuple[list[str], list[ast.stmt]]:
    path = PKG / filename
    text = path.read_text(encoding="utf-8")
    if filename == "store.py":
        text = text.replace(
            "self.db = PostgresDB(path) if _is_postgres_url(path) else SQLiteDB(path)",
            "if _is_postgres_url(path):\n            raise RuntimeError('PostgreSQL is not supported in the single-file relay/edge build; use SQLite')\n        self.db = SQLiteDB(path)",
        ).replace(
            'self.int_type = "BIGINT" if self.db.backend == "postgres" else "INTEGER"',
            'self.int_type = "INTEGER"',
        )
    tree = ast.parse(text)
    imports: list[str] = []
    nodes: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and node.level:
                continue
            statement = ast.unparse(node)
            if statement == "from __future__ import annotations":
                continue
            if statement not in imports:
                imports.append(statement)
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in exclude:
            continue
        if isinstance(node, ast.ClassDef) and node.name in keep_methods:
            node = _filter_class(node, keep_methods[node.name])
        nodes.append(node)
    return imports, nodes


CLI = r'''
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ez Pull relay/edge control program")
    parser.add_argument("--log-level", default="INFO")
    sub = parser.add_subparsers(dest="role", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--host", default="0.0.0.0")
        p.add_argument("--port", type=int, default=8080)
        p.add_argument("--token", default=os.environ.get("EZ_PULL_TOKEN", DEFAULT_TOKEN))

    p = sub.add_parser("relay", help="run as a relay node")
    common(p)
    p.add_argument("--server", required=True)
    p.add_argument("--server-token", default=os.environ.get("EZ_PULL_SERVER_TOKEN") or os.environ.get("EZ_PULL_REGISTER_TOKEN") or os.environ.get("EZ_PULL_TOKEN"))
    p.add_argument("--relay-token", default=os.environ.get("EZ_PULL_RELAY_TOKEN"))
    p.add_argument("--db", default=os.environ.get("EZ_PULL_DB", "/var/lib/ez-pull/relay.db"))
    p.add_argument("--id")
    p.add_argument("--name")
    p.add_argument("--public-url")
    p.add_argument("--packages", default="/var/lib/ez-pull/packages")
    p.set_defaults(func=run_relay)

    p = sub.add_parser("edge", help="run as an edge node")
    p.add_argument("--relay", required=True, help="comma-separated relay URLs in preferred order")
    p.add_argument("--token", default=os.environ.get("EZ_PULL_TOKEN", DEFAULT_TOKEN))
    p.add_argument("--id")
    p.add_argument("--name")
    p.add_argument("--arch", default="amd64", choices=["amd64", "arm64"])
    p.add_argument("--data", default="/var/lib/ez-pull/edge")
    p.add_argument("--env-file", default=os.environ.get("EZ_PULL_EDGE_ENV_FILE"))
    p.add_argument("--health-timeout", type=int, default=120)
    p.add_argument("--retry-interval", type=int, default=300)
    p.add_argument("--interval", type=float, default=60)
    p.add_argument("--jitter", type=float, default=10)
    p.add_argument("--env-upload-interval", type=float, default=_as_float(os.environ.get("EZ_PULL_ENV_UPLOAD_INTERVAL"), 300.0))
    p.set_defaults(func=run_edge)

    p = sub.add_parser("service", help="start, stop, restart, or inspect the local edge release containers")
    service_sub = p.add_subparsers(dest="service_cmd", required=True)
    service_options = argparse.ArgumentParser(add_help=False)
    service_options.add_argument("--data", default=default_edge_data_root())
    service_options.add_argument("--env-file", default=default_edge_service_env_file())
    service_options.add_argument("--health-timeout", type=int, default=120)
    service_sub.add_parser("start", parents=[service_options])
    service_sub.add_parser("stop", parents=[service_options])
    service_sub.add_parser("restart", parents=[service_options])
    service_sub.add_parser("status", parents=[service_options])
    p.set_defaults(func=run_edge_service)

    return parser


def main(argv=None):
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
'''


def build() -> str:
    import_statements: list[str] = []
    body: list[ast.stmt] = []
    for filename, exclude, keep_methods in MODULES:
        imports, nodes = _module_nodes(filename, exclude, keep_methods)
        for statement in imports:
            if statement not in import_statements:
                import_statements.append(statement)
        body.extend(nodes)

    header = [
        "#!/usr/bin/env python3",
        '"""Single-file Ez Pull relay/edge control program (generated; edit the ez_pull package, not this file)."""',
        "from __future__ import annotations",
    ]
    lines = [*header]
    lines.extend(import_statements)
    lines.append("")
    lines.extend(ast.unparse(node) for node in body)
    lines.extend(textwrap.dedent(CLI).strip().splitlines())
    lines.append("")
    lines.append('if __name__ == "__main__":')
    lines.append("    import sys")
    lines.append("    sys.exit(main())")
    return "\n".join(line if not line.endswith("\n") else line[:-1] for line in lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default=str(ROOT / "dist" / "single" / "ez_pull.py"))
    args = parser.parse_args()
    target = Path(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(build(), encoding="utf-8")
    print(target.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
