from __future__ import annotations

import sqlite3
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

from .constants import LOG

class DBIntegrityError(Exception):
    """Raised when a database unique or primary-key constraint is violated."""


class DBRow:
    """Positional and named row access matching ``sqlite3.Row`` semantics."""

    __slots__ = ("_keys", "_values")

    def __init__(self, keys: Iterable[str], values: Iterable[Any]):
        self._keys = tuple(keys)
        self._values = tuple(values)

    def keys(self) -> list[str]:
        return list(self._keys)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return self._values[self._keys.index(key)]

    def __iter__(self):
        return iter(zip(self._keys, self._values))

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return "DBRow(" + ", ".join(f"{key}={value!r}" for key, value in zip(self._keys, self._values)) + ")"


def _is_postgres_url(value: str) -> bool:
    return str(value).startswith(("postgresql://", "postgres://"))


def _pg_sql(sql: str) -> str:
    """Translate SQLite-style positional placeholders to psycopg placeholders."""
    return sql.replace("?", "%s")


def _pg_is_integrity_error(exc: Exception) -> bool:
    for klass in exc.__class__.__mro__:
        if klass.__name__ in {"UniqueViolation", "IntegrityError"}:
            return True
    return False


def _pg_connect(dsn: str):
    try:
        import psycopg

        return psycopg.connect(dsn)
    except ImportError:
        pass
    try:
        import psycopg2

        return psycopg2.connect(dsn)
    except ImportError:
        pass
    raise RuntimeError("PostgreSQL support requires the 'psycopg' or 'psycopg2' package")


class _PGCursor:
    """Small cursor adapter that returns DBRow values instead of bare tuples."""

    def __init__(self, cursor):
        self._cursor = cursor

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is None:
            return None
        return DBRow([item[0] for item in (self._cursor.description or ())], row)

    def fetchall(self):
        names = [item[0] for item in (self._cursor.description or ())]
        return [DBRow(names, row) for row in self._cursor.fetchall()]

    @property
    def rowcount(self):
        return self._cursor.rowcount


class SQLiteDB:
    """SQLite connection adapter used by Store."""

    backend = "sqlite"

    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=5.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        # Apply the busy timeout before switching to WAL; concurrent openers on
        # Windows otherwise fail with "database is locked" during the switch.
        self.conn.execute("PRAGMA busy_timeout=5000")
        for attempt in range(10):
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as exc:
                # WAL negotiation can return SQLITE_BUSY without invoking the
                # busy handler when several processes open a fresh database.
                if "locked" not in str(exc).lower() or attempt == 9:
                    raise
                time.sleep(0.05 * (attempt + 1))
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA wal_autocheckpoint=1000")

    def execute(self, sql: str, params=()):
        return self.conn.execute(sql, tuple(params))

    def executemany(self, sql: str, seq):
        return self.conn.executemany(sql, seq)

    def __enter__(self):
        self.conn.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self.conn.__exit__(exc_type, exc, tb)

    def table_columns(self, table: str) -> set[str]:
        return {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def checkpoint(self) -> None:
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def health_check(self) -> str:
        return self.conn.execute("PRAGMA quick_check").fetchone()[0]

    def integrity_error(self):
        return sqlite3.IntegrityError

    @contextmanager
    def migration(self):
        # sqlite3's default context manager does not begin a transaction for DDL.
        # IMMEDIATE also serializes initializers using different connections.
        self.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    def table_kind(self, table: str):
        row = self.execute("SELECT type FROM sqlite_master WHERE name=?", (table,)).fetchone()
        return row[0] if row else None

    def primary_key(self, table: str) -> tuple[str, ...]:
        rows = self.execute(f'PRAGMA table_info("{table}")').fetchall()
        return tuple(row[1] for row in sorted(rows, key=lambda row: row[5]) if row[5])

    def index_definition(self, name: str):
        row = self.execute("SELECT tbl_name,sql FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()
        if row is None:
            return None
        indexes = self.execute(f'PRAGMA index_list("{row[0]}")').fetchall()
        unique = next(bool(item[2]) for item in indexes if item[1] == name)
        columns = tuple(
            (item[2] or "<expression>") + (" DESC" if item[3] else "")
            for item in self.execute(f'PRAGMA index_xinfo("{name}")').fetchall() if item[5]
        )
        predicate = re.split(r"\bWHERE\b", row[1] or "", maxsplit=1, flags=re.I)
        return row[0], unique, columns, predicate[1] if len(predicate) == 2 else ""

    def acquire_migration_lock(self, key: int = 0) -> None:
        # Schema migration uses BEGIN IMMEDIATE; kept for the shared API.
        return None

    def close(self) -> None:
        self.conn.close()


class PostgresDB:
    """PostgreSQL connection adapter exposing the same surface as SQLiteDB.

    A single connection is shared by every handler thread; ``Store`` serialises
    access with its own lock.  Statements executed outside an explicit
    ``with db:`` block are committed immediately so a read never leaves the
    session "idle in transaction" (which PostgreSQL may kill), and a connection
    closed behind our back (server restart, failover, idle-session timeout) is
    re-established on the next statement instead of failing every request until
    the process restarts.
    """

    backend = "postgres"

    def __init__(self, dsn: str):
        self.path = dsn
        self._dsn = dsn
        self._depth = 0
        self._closed = False
        self._search_path = ""
        self.conn = _pg_connect(dsn)

    @staticmethod
    def _connection_lost(conn) -> bool:
        # psycopg3 exposes bool ``closed``/``broken``; psycopg2 uses 0/1/2.
        try:
            return bool(getattr(conn, "closed", False) or getattr(conn, "broken", False))
        except Exception:
            return True

    def _discard(self, conn) -> None:
        if self.conn is conn:
            self.conn = None
        try:
            conn.close()
        except Exception:
            pass

    @staticmethod
    def _rollback_quietly(conn) -> None:
        try:
            conn.rollback()
        except Exception:
            pass

    def _ensure_connection(self):
        conn = self.conn
        if conn is not None and not self._connection_lost(conn):
            return conn
        if self._closed:
            raise RuntimeError("PostgreSQL connection has been closed")
        if conn is not None:
            self._discard(conn)
        LOG.warning("PostgreSQL connection is closed; reconnecting")
        conn = _pg_connect(self._dsn)
        self.conn = conn
        if self._search_path:
            # Session settings are lost with the old backend; restore the
            # schema pinned by migration() so unqualified SQL keeps resolving.
            cursor = conn.cursor()
            try:
                cursor.execute(f"SET search_path TO {self._search_path}, pg_temp")
                cursor.close()
                conn.commit()
            except BaseException:
                self._discard(conn)
                raise
        return conn

    def _execute(self, sql: str, params, many: bool = False):
        items = [tuple(item) for item in params] if many else tuple(params)
        attempt = 0
        while True:
            conn = self._ensure_connection()
            cursor = conn.cursor()
            try:
                if many:
                    cursor.executemany(_pg_sql(sql), items)
                else:
                    cursor.execute(_pg_sql(sql), items)
            except Exception as exc:
                lost = self._depth == 0 and self._connection_lost(conn)
                if lost:
                    self._discard(conn)
                    if attempt == 0:
                        # Nothing of this statement's implicit transaction can
                        # survive a lost connection, so retrying is safe.
                        attempt += 1
                        continue
                elif self._depth == 0:
                    self._rollback_quietly(conn)
                if _pg_is_integrity_error(exc):
                    raise DBIntegrityError(str(exc)) from exc
                raise
            if self._depth == 0:
                try:
                    conn.commit()
                except Exception:
                    self._discard(conn)
                    raise
            return _PGCursor(cursor)

    def execute(self, sql: str, params=()):
        return self._execute(sql, params)

    def executemany(self, sql: str, seq):
        return self._execute(sql, seq, many=True)

    def __enter__(self):
        self._depth += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._depth:
            self._depth -= 1
        conn = self.conn
        if conn is None:
            return False
        if exc_type is None:
            try:
                conn.commit()
            except Exception:
                self._discard(conn)
                raise
        else:
            self._rollback_quietly(conn)
        return False

    @contextmanager
    def migration(self):
        with self:
            self.acquire_migration_lock()
            schema = self.execute("SELECT current_schema()").fetchone()[0]
            if not schema:
                raise RuntimeError("PostgreSQL 目标 schema 不存在，请配置 search_path")
            # Pin all subsequent unqualified SQL to the same schema that metadata
            # probes use, rather than resolving old tables from later search_path entries.
            quoted = '"' + schema.replace('"', '""') + '"'
            self.execute(f"SET search_path TO {quoted}, pg_temp")
            self._search_path = quoted
            yield

    def table_kind(self, table: str):
        row = self.execute(
            "SELECT c.relkind FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=current_schema() AND c.relname=?", (table,),
        ).fetchone()
        if not row:
            return None
        return "table" if row[0] in ("r", "p") else "other"

    def table_columns(self, table: str) -> set[str]:
        rows = self.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name=? ORDER BY ordinal_position",
            (table,),
        ).fetchall()
        return {row[0] for row in rows}

    def primary_key(self, table: str) -> tuple[str, ...]:
        rows = self.execute(
            "SELECT a.attname FROM pg_catalog.pg_index i "
            "JOIN pg_catalog.pg_class t ON t.oid=i.indrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid=t.relnamespace "
            "CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(attnum,ord) "
            "JOIN pg_catalog.pg_attribute a ON a.attrelid=t.oid AND a.attnum=k.attnum "
            "WHERE n.nspname=current_schema() AND t.relname=? AND i.indisprimary ORDER BY k.ord",
            (table,),
        ).fetchall()
        return tuple(row[0] for row in rows)

    def index_definition(self, name: str):
        row = self.execute(
            "SELECT t.relname,i.indisunique,pg_catalog.pg_get_expr(i.indpred,i.indrelid),i.indexrelid "
            "FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class idx ON idx.oid=i.indexrelid "
            "JOIN pg_catalog.pg_class t ON t.oid=i.indrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid=idx.relnamespace "
            "WHERE n.nspname=current_schema() AND idx.relname=?", (name,),
        ).fetchone()
        if not row:
            return None
        columns = self.execute(
            "SELECT a.attname,(i.indoption[(k.ord-1)::int] & 1)<>0 "
            "FROM pg_catalog.pg_index i "
            "CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(attnum,ord) "
            "LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.attnum "
            "WHERE i.indexrelid=? AND k.ord<=i.indnkeyatts ORDER BY k.ord",
            (row[3],),
        ).fetchall()
        column_names = tuple((item[0] or "<expression>") + (" DESC" if item[1] else "") for item in columns)
        return row[0], bool(row[1]), column_names, row[2] or ""

    def checkpoint(self) -> None:
        # PostgreSQL manages its own checkpoints; nothing to force here.
        return None

    def health_check(self) -> str:
        self.execute("SELECT 1").fetchone()
        return "ok"

    def integrity_error(self):
        return DBIntegrityError

    def acquire_migration_lock(self, key: int = 8675309) -> None:
        cursor = self._ensure_connection().cursor()
        try:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", (key,))
        finally:
            cursor.close()

    def close(self) -> None:
        self._closed = True
        conn, self.conn = self.conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# Tables owned by Ez Pull and the columns each must contain. Optional columns
# added by later versions are not required here; Store adds them on startup.
_SCHEMA_TABLES = {
    "ez_pull_relays": ("id name base_url last_seen metadata token_hash group_id sync_status sync_package", "id"),
    "ez_pull_edges": ("id relay_id name arch last_seen current_version target_version status metadata", "id"),
    "ez_pull_desired_releases": ("app channel version config updated_at", "app channel"),
    "ez_pull_telemetry_snapshots": ("edge_id relay_id payload updated_at pending last_attempt_at", "edge_id"),
    "ez_pull_deployment_events": ("id relay_id edge_id seq event_type payload created_at", "id"),
    "ez_pull_relay_event_cursors": ("edge_id seq", "edge_id"),
    "ez_pull_commands": ("id relay_id edge_id command payload status created_at updated_at result", "id"),
    "ez_pull_package_artifacts": ("app version arch relative_path sha256 size source_id created_at updated_at metadata", "app version arch"),
    "ez_pull_audit_events": ("id action actor payload created_at", "id"),
    "ez_pull_signed_requests": ("request_id node_id expires_at", "request_id"),
    "ez_pull_retired_nodes": ("node_id kind retired_at", "node_id kind"),
    "ez_pull_telemetry_batches": ("batch_id relay_id payload_sha256 response created_at", "batch_id"),
    "ez_pull_package_sources": ("id name url amd64_url arm64_url auth_type username secret enabled last_sync_at last_sync_status last_sync_error created_at updated_at", "id"),
    "ez_pull_relay_groups": ("id name description pull_mode min_version max_version created_at updated_at", "id"),
    "ez_pull_relay_group_sources": ("group_id source_id", "group_id source_id"),
    "ez_pull_relay_group_policies": ("group_id app pull_mode min_version max_version created_at updated_at", "group_id app"),
    "ez_pull_relay_group_policy_sources": ("group_id app source_id", "group_id app source_id"),
    "ez_pull_targeted_releases": ("id app version config channel created_at updated_at", "id"),
    "ez_pull_targeted_release_groups": ("release_id group_id", "release_id group_id"),
}


def _normalize_index_predicate(value: str) -> str:
    # PostgreSQL adds casts/parentheses when deparsing a text comparison.
    return re.sub(r"[\s()\";]|::text", "", value)


def _check_schema_tables(db) -> None:
    for table, (required, primary) in _SCHEMA_TABLES.items():
        kind = db.table_kind(table)
        if kind is None:
            continue
        if kind != "table" or not set(required.split()) <= db.table_columns(table) or db.primary_key(table) != tuple(primary.split()):
            raise RuntimeError(f"表 {table} 结构不符合 Ez Pull 已知版本，请备份并人工核实归属")


def _check_schema_indexes(db) -> None:
    for statement in _INDEX_STATEMENTS:
        match = re.fullmatch(
            r"CREATE (UNIQUE )?INDEX IF NOT EXISTS (\w+) ON (\w+)\(([^)]+)\)(?: WHERE (.+))?",
            statement,
        )
        unique, name, table, column_text, predicate = match.groups()
        existing = db.index_definition(name)
        if existing is None:
            continue
        columns = tuple(column.strip() for column in column_text.split(","))
        actual_table, actual_unique, actual_columns, actual_predicate = existing
        if (actual_table != table or actual_unique != bool(unique)
                or tuple(column.lower() for column in actual_columns) != tuple(column.lower() for column in columns)
                or _normalize_index_predicate(actual_predicate) != _normalize_index_predicate(predicate or "")):
            raise RuntimeError(f"索引 {name} 结构或所属表不符合预期，请人工确认，禁止自动覆盖")


_SCHEMA_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS ez_pull_relays(
      id TEXT PRIMARY KEY, name TEXT NOT NULL, base_url TEXT,
      last_seen INTEGER NOT NULL, metadata TEXT NOT NULL DEFAULT '{}',
      token_hash TEXT, group_id TEXT,
      sync_status TEXT NOT NULL DEFAULT 'ONLINE',
      sync_package TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_edges(
      id TEXT PRIMARY KEY, relay_id TEXT NOT NULL, name TEXT NOT NULL,
      arch TEXT NOT NULL, last_seen INTEGER NOT NULL,
      current_version TEXT, target_version TEXT, status TEXT,
      metadata TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_desired_releases(
      app TEXT NOT NULL, channel TEXT NOT NULL DEFAULT 'stable',
      version TEXT NOT NULL, config TEXT NOT NULL,
      updated_at INTEGER NOT NULL,
      PRIMARY KEY(app, channel)
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_telemetry_snapshots(
      edge_id TEXT PRIMARY KEY, relay_id TEXT NOT NULL, payload TEXT NOT NULL,
      updated_at INTEGER NOT NULL, pending INTEGER NOT NULL DEFAULT 1,
      last_attempt_at INTEGER
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_deployment_events(
      id TEXT PRIMARY KEY, relay_id TEXT NOT NULL, edge_id TEXT NOT NULL,
      seq INTEGER NOT NULL, event_type TEXT NOT NULL, payload TEXT NOT NULL,
      created_at INTEGER NOT NULL, UNIQUE(relay_id, edge_id, seq)
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_relay_event_cursors(
      edge_id TEXT PRIMARY KEY, seq INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_commands(
      id TEXT PRIMARY KEY, relay_id TEXT NOT NULL, edge_id TEXT,
      command TEXT NOT NULL, payload TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'PENDING', created_at INTEGER NOT NULL,
      updated_at INTEGER, result TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_package_artifacts(
      app TEXT NOT NULL, version TEXT NOT NULL, arch TEXT NOT NULL,
      relative_path TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
      source_id TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
      metadata TEXT NOT NULL DEFAULT '{}',
      PRIMARY KEY(app, version, arch)
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_audit_events(
      id TEXT PRIMARY KEY, action TEXT NOT NULL, actor TEXT,
      payload TEXT NOT NULL, created_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_signed_requests(
      request_id TEXT PRIMARY KEY, node_id TEXT NOT NULL,
      expires_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_retired_nodes(
      node_id TEXT NOT NULL, kind TEXT NOT NULL,
      retired_at INTEGER NOT NULL,
      PRIMARY KEY(node_id, kind)
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_telemetry_batches(
      batch_id TEXT PRIMARY KEY, relay_id TEXT NOT NULL,
      payload_sha256 TEXT NOT NULL, response TEXT NOT NULL,
      created_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_package_sources(
      id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL,
      amd64_url TEXT, arm64_url TEXT,
      auth_type TEXT NOT NULL DEFAULT 'none', username TEXT,
      secret TEXT, enabled INTEGER NOT NULL DEFAULT 1,
      last_sync_at INTEGER, last_sync_status TEXT, last_sync_error TEXT,
      created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_relay_groups(
      id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
      pull_mode TEXT NOT NULL DEFAULT 'latest', min_version TEXT, max_version TEXT,
      created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_relay_group_sources(
      group_id TEXT NOT NULL, source_id TEXT NOT NULL,
      PRIMARY KEY(group_id, source_id)
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_relay_group_policies(
      group_id TEXT NOT NULL, app TEXT NOT NULL,
      pull_mode TEXT NOT NULL DEFAULT 'latest', min_version TEXT, max_version TEXT,
      created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
      PRIMARY KEY(group_id, app)
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_relay_group_policy_sources(
      group_id TEXT NOT NULL, app TEXT NOT NULL, source_id TEXT NOT NULL,
      PRIMARY KEY(group_id, app, source_id)
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_targeted_releases(
      id TEXT PRIMARY KEY, app TEXT NOT NULL, version TEXT NOT NULL,
      config TEXT NOT NULL DEFAULT '{}', channel TEXT NOT NULL DEFAULT 'stable',
      created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ez_pull_targeted_release_groups(
      release_id TEXT NOT NULL, group_id TEXT NOT NULL,
      PRIMARY KEY(release_id, group_id)
    )""",
]


_INDEX_STATEMENTS = [
    "CREATE INDEX IF NOT EXISTS idx_deployment_events_relay_created ON ez_pull_deployment_events(relay_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_deployment_events_edge_created ON ez_pull_deployment_events(edge_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_events_created ON ez_pull_audit_events(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_edges_relay_status_seen ON ez_pull_edges(relay_id, status, last_seen)",
    "CREATE INDEX IF NOT EXISTS idx_signed_requests_expires ON ez_pull_signed_requests(expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_relays_group ON ez_pull_relays(group_id)",
    "CREATE INDEX IF NOT EXISTS idx_group_sources_source ON ez_pull_relay_group_sources(source_id)",
    "CREATE INDEX IF NOT EXISTS idx_group_policies_app ON ez_pull_relay_group_policies(app)",
    "CREATE INDEX IF NOT EXISTS idx_group_policy_sources_source ON ez_pull_relay_group_policy_sources(source_id)",
    "CREATE INDEX IF NOT EXISTS idx_targeted_releases_app ON ez_pull_targeted_releases(app)",
    "CREATE INDEX IF NOT EXISTS idx_targeted_release_groups_group ON ez_pull_targeted_release_groups(group_id)",
]



