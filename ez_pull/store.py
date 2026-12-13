from __future__ import annotations

import hashlib
import hmac
import json
import threading
import uuid
from collections import defaultdict
from typing import Any, Iterable, Optional

from .constants import (
    DEFAULT_PAGE_SIZE,
    EDGE_OFFLINE_TIMEOUT_MS,
    LOG,
    MAX_PAGE_SIZE,
    MAX_TELEMETRY_BATCH_BYTES,
    MAX_TELEMETRY_EVENTS,
    PULL_MODES,
    REQUEST_ID_TTL_SECONDS,
    RELAY_OFFLINE_TIMEOUT_MS,
)
from .db import (
    SQLiteDB, PostgresDB, _INDEX_STATEMENTS, _SCHEMA_STATEMENTS,
    _check_schema_tables, _check_schema_indexes, _is_postgres_url,
)
from .util import json_bytes, now_ms, safe_package_component, version_key

class Store:
    """Storage layer backed by SQLite (default) or PostgreSQL via a URL."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self.db = PostgresDB(path) if _is_postgres_url(path) else SQLiteDB(path)
        self.int_type = "BIGINT" if self.db.backend == "postgres" else "INTEGER"
        try:
            self._init_schema()
        except BaseException:
            self.db.close()
            raise

    @property
    def backend(self) -> str:
        return self.db.backend

    def _init_schema(self) -> None:
        with self._lock, self.db.migration():
            _check_schema_tables(self.db)
            for statement in _SCHEMA_STATEMENTS:
                self.db.execute(statement.replace("INTEGER", self.int_type))

            package_columns = self.db.table_columns("ez_pull_package_sources")
            for column, column_type in (
                ("amd64_url", "TEXT"),
                ("arm64_url", "TEXT"),
                ("last_sync_at", self.int_type),
                ("last_sync_status", "TEXT"),
                ("last_sync_error", "TEXT"),
            ):
                if column not in package_columns:
                    self.db.execute(f"ALTER TABLE ez_pull_package_sources ADD COLUMN {column} {column_type}")

            relay_columns = self.db.table_columns("ez_pull_relays")
            for column, definition in (
                ("token_hash", "TEXT"),
                ("group_id", "TEXT"),
                ("sync_status", "TEXT NOT NULL DEFAULT 'ONLINE'"),
                ("sync_package", "TEXT NOT NULL DEFAULT ''"),
            ):
                if column not in relay_columns:
                    self.db.execute(f"ALTER TABLE ez_pull_relays ADD COLUMN {column} {definition}")

            snapshot_columns = self.db.table_columns("ez_pull_telemetry_snapshots")
            if "pending" not in snapshot_columns:
                self.db.execute(f"ALTER TABLE ez_pull_telemetry_snapshots ADD COLUMN pending {self.int_type} NOT NULL DEFAULT 1")
            if "last_attempt_at" not in snapshot_columns:
                self.db.execute(f"ALTER TABLE ez_pull_telemetry_snapshots ADD COLUMN last_attempt_at {self.int_type}")

            command_columns = self.db.table_columns("ez_pull_commands")
            if "updated_at" not in command_columns:
                self.db.execute(f"ALTER TABLE ez_pull_commands ADD COLUMN updated_at {self.int_type}")
            if "result" not in command_columns:
                self.db.execute("ALTER TABLE ez_pull_commands ADD COLUMN result TEXT")

            if "channel" not in self.db.table_columns("ez_pull_desired_releases"):
                # This retired table has no runtime writers. Preserve its original
                # primary key, extra columns and custom indexes instead of rebuilding it.
                self.db.execute("ALTER TABLE ez_pull_desired_releases ADD COLUMN channel TEXT NOT NULL DEFAULT 'stable'")

            _check_schema_indexes(self.db)
            for statement in _INDEX_STATEMENTS:
                self.db.execute(statement)

    def checkpoint(self) -> None:
        self.db.checkpoint()

    def health_check(self) -> str:
        return self.db.health_check()

    def close(self) -> None:
        with self._lock:
            try:
                self.db.checkpoint()
            except Exception:
                LOG.exception("database checkpoint failed")
            self.db.close()

    def register_relay(self, relay_id: str, name: str, base_url: str = "", metadata: Optional[dict] = None) -> None:
        metadata = dict(metadata or {})
        relay_token = str(metadata.pop("relay_token", "") or "")
        token_hash = hashlib.sha256(relay_token.encode()).hexdigest() if relay_token else None
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO ez_pull_relays(id,name,base_url,last_seen,metadata,token_hash) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name,base_url=excluded.base_url,last_seen=excluded.last_seen,metadata=excluded.metadata,token_hash=COALESCE(excluded.token_hash,ez_pull_relays.token_hash)",
                (relay_id, name, base_url, now_ms(), json.dumps(metadata), token_hash),
            )

    def verify_relay_token(self, relay_id: str, token: str) -> bool:
        with self._lock:
            row = self.db.execute("SELECT token_hash FROM ez_pull_relays WHERE id=?", (relay_id,)).fetchone()
            return bool(row and row[0] and hmac.compare_digest(row[0], hashlib.sha256(token.encode()).hexdigest()))

    def relay_token_registered(self, relay_id: str) -> bool:
        """Return True when a relay already has a token that it must prove."""
        with self._lock:
            row = self.db.execute("SELECT token_hash FROM ez_pull_relays WHERE id=?", (relay_id,)).fetchone()
            return bool(row and row[0])

    def upsert_relay_group(self, group: dict) -> str:
        group_id = safe_package_component(group.get("id") or str(uuid.uuid4()), "group id")
        name = str(group.get("name") or group_id).strip()
        if not name:
            raise ValueError("group name is required")
        mode = str(group.get("pull_mode") or "latest").lower()
        if mode not in PULL_MODES:
            raise ValueError("pull_mode must be latest, dev, stable or range")
        minimum = str(group.get("min_version") or "").strip() or None
        maximum = str(group.get("max_version") or "").strip() or None
        if mode == "range" and minimum and maximum and version_key(minimum) > version_key(maximum):
            raise ValueError("min_version must not exceed max_version")
        raw_source_ids = group.get("source_ids") or []
        if isinstance(raw_source_ids, str):
            raw_source_ids = raw_source_ids.split(",")
        source_ids = [str(item).strip() for item in raw_source_ids if str(item).strip()]
        with self._lock, self.db:
            for source_id in source_ids:
                if not self.db.execute("SELECT 1 FROM ez_pull_package_sources WHERE id=?", (source_id,)).fetchone():
                    raise ValueError(f"source not found: {source_id}")
            timestamp = now_ms()
            self.db.execute(
                "INSERT INTO ez_pull_relay_groups(id,name,description,pull_mode,min_version,max_version,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name,description=excluded.description,pull_mode=excluded.pull_mode,min_version=excluded.min_version,max_version=excluded.max_version,updated_at=excluded.updated_at",
                (group_id, name, str(group.get("description") or ""), mode, minimum, maximum, timestamp, timestamp),
            )
            self.db.execute("DELETE FROM ez_pull_relay_group_sources WHERE group_id=?", (group_id,))
            self.db.executemany("INSERT INTO ez_pull_relay_group_sources(group_id,source_id) VALUES(?,?)", [(group_id, source_id) for source_id in source_ids])
        return group_id

    def list_relay_groups(self) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM ez_pull_relay_groups ORDER BY name").fetchall()
            groups = []
            for row in rows:
                item = dict(row)
                item["source_ids"] = [r[0] for r in self.db.execute("SELECT source_id FROM ez_pull_relay_group_sources WHERE group_id=? ORDER BY source_id", (row["id"],)).fetchall()]
                item["relay_ids"] = [r[0] for r in self.db.execute("SELECT id FROM ez_pull_relays WHERE group_id=? ORDER BY id", (row["id"],)).fetchall()]
                item["policies"] = self.list_group_policies(row["id"])
                groups.append(item)
            return groups

    def delete_relay_group(self, group_id: str) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE ez_pull_relays SET group_id=NULL WHERE group_id=?", (group_id,))
            self.db.execute("DELETE FROM ez_pull_relay_group_sources WHERE group_id=?", (group_id,))
            self.db.execute("DELETE FROM ez_pull_relay_groups WHERE id=?", (group_id,))

    def delete_relay(self, relay_id: str) -> int:
        with self._lock, self.db:
            if not self.db.execute("SELECT 1 FROM ez_pull_relays WHERE id=?", (relay_id,)).fetchone():
                return 0
            self._delete_relay_rows(relay_id)
            return 1

    def purge_offline_relays(self) -> dict:
        cutoff = now_ms() - RELAY_OFFLINE_TIMEOUT_MS
        with self._lock, self.db:
            rows = self.db.execute(
                "SELECT id FROM ez_pull_relays WHERE sync_status='OFFLINE' OR last_seen<?",
                (cutoff,),
            ).fetchall()
            relay_ids = [str(row["id"]) for row in rows]
            for relay_id in relay_ids:
                self._delete_relay_rows(relay_id)
            return {"deleted": len(relay_ids), "ids": relay_ids}

    def _delete_relay_rows(self, relay_id: str) -> None:
        self.db.execute("DELETE FROM ez_pull_telemetry_snapshots WHERE relay_id=?", (relay_id,))
        self.db.execute("DELETE FROM ez_pull_deployment_events WHERE relay_id=?", (relay_id,))
        self.db.execute("DELETE FROM ez_pull_relay_event_cursors WHERE edge_id IN (SELECT id FROM ez_pull_edges WHERE relay_id=?)", (relay_id,))
        self.db.execute("DELETE FROM ez_pull_commands WHERE relay_id=?", (relay_id,))
        self.db.execute("DELETE FROM ez_pull_signed_requests WHERE node_id IN (SELECT id FROM ez_pull_edges WHERE relay_id=?)", (relay_id,))
        self.db.execute("DELETE FROM ez_pull_signed_requests WHERE node_id=?", (relay_id,))
        self.db.execute("DELETE FROM ez_pull_telemetry_batches WHERE relay_id=?", (relay_id,))
        self.db.execute("DELETE FROM ez_pull_edges WHERE relay_id=?", (relay_id,))
        self.db.execute("DELETE FROM ez_pull_relays WHERE id=?", (relay_id,))
        self.db.execute(
            "INSERT INTO ez_pull_retired_nodes(node_id,kind,retired_at) VALUES(?,?,?) "
            "ON CONFLICT(node_id,kind) DO UPDATE SET retired_at=excluded.retired_at",
            (relay_id, "relay", now_ms()),
        )

    def assign_relay_group(self, relay_id: str, group_id: Optional[str]) -> None:
        with self._lock, self.db:
            if not self.db.execute("SELECT 1 FROM ez_pull_relays WHERE id=?", (relay_id,)).fetchone():
                raise ValueError("relay not found")
            if group_id and not self.db.execute("SELECT 1 FROM ez_pull_relay_groups WHERE id=?", (group_id,)).fetchone():
                raise ValueError("group not found")
            self.db.execute("UPDATE ez_pull_relays SET group_id=? WHERE id=?", (group_id or None, relay_id))

    def relay_group(self, relay_id: str) -> Optional[dict]:
        with self._lock:
            row = self.db.execute("SELECT g.* FROM ez_pull_relay_groups g JOIN ez_pull_relays r ON r.group_id=g.id WHERE r.id=?", (relay_id,)).fetchone()
            if not row:
                return None
            item = dict(row)
            item["source_ids"] = {r[0] for r in self.db.execute("SELECT source_id FROM ez_pull_relay_group_sources WHERE group_id=?", (row["id"],)).fetchall()}
            return item

    def source_allowed_for_relay(self, relay_id: str, source_id: str) -> bool:
        group = self.relay_group(relay_id)
        return not group or not group["source_ids"] or source_id in group["source_ids"]

    def upsert_group_policy(self, group_id: str, policy: dict) -> None:
        app = safe_package_component(policy.get("app"), "app")
        mode = str(policy.get("pull_mode") or "latest").lower()
        if mode not in PULL_MODES:
            raise ValueError("pull_mode must be latest, dev, stable or range")
        minimum = str(policy.get("min_version") or "").strip() or None
        maximum = str(policy.get("max_version") or "").strip() or None
        if mode == "range" and minimum and maximum and version_key(minimum) > version_key(maximum):
            raise ValueError("min_version must not exceed max_version")
        raw_source_ids = policy.get("source_ids") or []
        if isinstance(raw_source_ids, str):
            raw_source_ids = raw_source_ids.split(",")
        source_ids = [str(item).strip() for item in raw_source_ids if str(item).strip()]
        with self._lock, self.db:
            if not self.db.execute("SELECT 1 FROM ez_pull_relay_groups WHERE id=?", (group_id,)).fetchone():
                raise ValueError("group not found")
            for source_id in source_ids:
                if not self.db.execute("SELECT 1 FROM ez_pull_package_sources WHERE id=?", (source_id,)).fetchone():
                    raise ValueError(f"source not found: {source_id}")
            timestamp = now_ms()
            self.db.execute(
                "INSERT INTO ez_pull_relay_group_policies(group_id,app,pull_mode,min_version,max_version,created_at,updated_at) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(group_id,app) DO UPDATE SET pull_mode=excluded.pull_mode,min_version=excluded.min_version,max_version=excluded.max_version,updated_at=excluded.updated_at",
                (group_id, app, mode, minimum, maximum, timestamp, timestamp),
            )
            self.db.execute("DELETE FROM ez_pull_relay_group_policy_sources WHERE group_id=? AND app=?", (group_id, app))
            self.db.executemany("INSERT INTO ez_pull_relay_group_policy_sources(group_id,app,source_id) VALUES(?,?,?)", [(group_id, app, source_id) for source_id in source_ids])

    def list_group_policies(self, group_id: Optional[str] = None) -> list[dict]:
        with self._lock:
            query = "SELECT * FROM ez_pull_relay_group_policies"
            params: list[Any] = []
            if group_id:
                query += " WHERE group_id=?"
                params.append(group_id)
            query += " ORDER BY group_id,app"
            rows = self.db.execute(query, params).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["source_ids"] = [r[0] for r in self.db.execute("SELECT source_id FROM ez_pull_relay_group_policy_sources WHERE group_id=? AND app=? ORDER BY source_id", (row["group_id"], row["app"])).fetchall()]
                result.append(item)
            return result

    def delete_group_policy(self, group_id: str, app: str) -> None:
        with self._lock, self.db:
            self.db.execute("DELETE FROM ez_pull_relay_group_policy_sources WHERE group_id=? AND app=?", (group_id, app))
            self.db.execute("DELETE FROM ez_pull_relay_group_policies WHERE group_id=? AND app=?", (group_id, app))

    def desired_for_relay(self, relay_id: str) -> list[dict]:
        """Return only the targeted releases explicitly assigned to the relay's group.

        Stable/dev channel publishing is retired: a relay receives packages only
        after a platform deployment targets its factory group. Ungrouped relays
        and groups without a targeted release therefore receive an empty list,
        so devices belonging to unassigned factories are never updated by
        default.
        """
        group = self.relay_group(relay_id)
        if not group:
            return []
        merged: dict[str, dict] = {}
        # 同一分组对同一应用保留最新一次部署目标，后建部署可以回滚到低版本。
        for target in self.targeted_releases_for_group(group["id"]):
            app = str(target["app"] or "")
            if app in merged:
                continue
            hosted = self._host_desired([{"app": target["app"], "version": target["version"], "config": target["config"]}])
            item = hosted[0] if hosted else {"app": target["app"], "version": target["version"], "config": dict(target["config"] or {})}
            item.setdefault("updated_at", target.get("updated_at"))
            item["pull_policy"] = {
                "mode": "targeted",
                "min_version": None,
                "max_version": None,
                "group_id": group["id"],
                "app": app,
                "scope": "targeted",
                "release_id": target["id"],
            }
            merged[app] = item
        return [merged[app] for app in sorted(merged)]

    def _host_desired(self, items: list[dict]) -> list[dict]:
        result = []
        for item in items:
            config = dict(item.get("config") or {})
            config.pop("source_id", None)
            config.pop("source_bearer", None)
            app = str(item.get("app") or "")
            version = str(item.get("version") or "")
            artifacts = self.list_package_artifacts(app, version, MAX_PAGE_SIZE)
            if artifacts:
                config["package_paths"] = {str(artifact["arch"]): str(artifact["relative_path"]) for artifact in artifacts}
            result.append({**item, "config": config})
        return result

    def upsert_targeted_release(self, app: str, version: str, group_ids: Iterable[str], config: Optional[dict] = None, release_id: Optional[str] = None) -> str:
        """Pin a hosted package release to one or more factory relay groups."""
        app = safe_package_component(app, "app")
        version = safe_package_component(version, "version")
        raw_group_ids = [str(item).strip() for item in (group_ids or []) if str(item).strip()]
        if not raw_group_ids:
            raise ValueError("at least one factory group is required")
        unique_group_ids = list(dict.fromkeys(raw_group_ids))
        target_id = str(release_id or "").strip() or str(uuid.uuid4())
        with self._lock, self.db:
            return self._write_targeted_release(app, version, unique_group_ids, config, target_id)

    def _write_targeted_release(self, app, version, unique_group_ids, config, target_id):
        """仅写入当前事务，供工厂分组与目标、审计原子提交。"""
        if not self.list_package_artifacts(app, version, 1):
            raise ValueError(f"package release not found: {app} {version}")
        for group_id in unique_group_ids:
            if not self.db.execute("SELECT 1 FROM ez_pull_relay_groups WHERE id=?", (group_id,)).fetchone():
                raise ValueError(f"factory group not found: {group_id}")
        # 同一分组同一应用只保留最近一次部署目标；旧目标若仍被其他
        # 分组引用则只解除当前分组，避免误删其他工厂的发布。
        placeholders = ",".join("?" for _ in unique_group_ids)
        old_ids = {
            str(row[0])
            for row in self.db.execute(
                "SELECT DISTINCT t.id FROM ez_pull_targeted_releases t "
                "JOIN ez_pull_targeted_release_groups tg ON tg.release_id=t.id "
                f"WHERE tg.group_id IN ({placeholders}) AND t.app=? AND t.id<>?",
                (*unique_group_ids, app, target_id),
            ).fetchall()
        }
        for old_id in old_ids:
            self.db.execute(
                f"DELETE FROM ez_pull_targeted_release_groups WHERE release_id=? AND group_id IN ({placeholders})",
                (old_id, *unique_group_ids),
            )
            remaining = self.db.execute(
                "SELECT COUNT(*) FROM ez_pull_targeted_release_groups WHERE release_id=?",
                (old_id,),
            ).fetchone()[0]
            if not remaining:
                self.db.execute(
                    "DELETE FROM ez_pull_targeted_releases WHERE id=?",
                    (old_id,),
                )
        timestamp = now_ms()
        self.db.execute(
            "INSERT INTO ez_pull_targeted_releases(id,app,version,config,created_at,updated_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET app=excluded.app,version=excluded.version,config=excluded.config,updated_at=excluded.updated_at",
            (target_id, app, version, json.dumps(config or {}), timestamp, timestamp),
        )
        self.db.execute("DELETE FROM ez_pull_targeted_release_groups WHERE release_id=?", (target_id,))
        self.db.executemany("INSERT INTO ez_pull_targeted_release_groups(release_id,group_id) VALUES(?,?)", [(target_id, group_id) for group_id in unique_group_ids])
        return target_id

    def list_targeted_releases(self) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM ez_pull_targeted_releases ORDER BY app,version,created_at DESC").fetchall()
            result = []
            for row in rows:
                item = dict(row)
                try:
                    item["config"] = json.loads(item.get("config") or "{}")
                except (TypeError, ValueError):
                    item["config"] = {}
                item["group_ids"] = [r[0] for r in self.db.execute("SELECT group_id FROM ez_pull_targeted_release_groups WHERE release_id=? ORDER BY group_id", (row["id"],)).fetchall()]
                result.append(item)
            return result

    def delete_targeted_release(self, release_id: str) -> bool:
        with self._lock, self.db:
            self.db.execute("DELETE FROM ez_pull_targeted_release_groups WHERE release_id=?", (release_id,))
            cursor = self.db.execute("DELETE FROM ez_pull_targeted_releases WHERE id=?", (release_id,))
            return bool(cursor.rowcount)

    def targeted_releases_for_group(self, group_id: str) -> list[dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT t.* FROM ez_pull_targeted_releases t JOIN ez_pull_targeted_release_groups tg ON tg.release_id=t.id WHERE tg.group_id=? ORDER BY t.created_at DESC,t.version DESC",
                (group_id,),
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                try:
                    item["config"] = json.loads(item.get("config") or "{}")
                except (TypeError, ValueError):
                    item["config"] = {}
                item["group_ids"] = [group_id]
                result.append(item)
            return result

    def register_edge(self, edge_id: str, relay_id: str, name: str, arch: str, metadata: Optional[dict] = None) -> None:
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO ez_pull_edges(id,relay_id,name,arch,last_seen,status,metadata) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET relay_id=excluded.relay_id,name=excluded.name,arch=excluded.arch,last_seen=excluded.last_seen,metadata=excluded.metadata",
                (edge_id, relay_id, name, arch, now_ms(), "REGISTERED", json.dumps(metadata or {})),
            )

    def upsert_package_artifact(self, app: str, version: str, arch: str, relative_path: str, sha256: str, size: int, source_id: Optional[str] = None, metadata: Optional[dict] = None) -> None:
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO ez_pull_package_artifacts(app,version,arch,relative_path,sha256,size,source_id,created_at,updated_at,metadata) VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(app,version,arch) DO UPDATE SET relative_path=excluded.relative_path,sha256=excluded.sha256,size=excluded.size,source_id=excluded.source_id,updated_at=excluded.updated_at,metadata=excluded.metadata",
                (app, version, arch, relative_path, sha256, int(size), source_id, now_ms(), now_ms(), json.dumps(metadata or {})),
            )

    def targeted_release_exists(self, app: str, version: str) -> bool:
        """Return whether a target release still references this app version."""
        with self._lock:
            return bool(
                self.db.execute(
                    "SELECT 1 FROM ez_pull_targeted_releases WHERE app=? AND version=? LIMIT 1",
                    (app, version),
                ).fetchone()
            )

    def delete_package_release(self, app: str, version: str) -> int:
        """Delete all architecture artifacts for a release that is not targeted."""
        app = safe_package_component(app, "app")
        version = safe_package_component(version, "version")
        if self.targeted_release_exists(app, version):
            raise ValueError("cannot delete a currently targeted release; delete the targeted release first")
        with self._lock, self.db:
            result = self.db.execute("DELETE FROM ez_pull_package_artifacts WHERE app=? AND version=?", (app, version))
            return int(result.rowcount or 0)

    def get_package_artifact(self, app: str, version: str, arch: str) -> Optional[dict]:
        with self._lock:
            row = self.db.execute("SELECT * FROM ez_pull_package_artifacts WHERE app=? AND version=? AND arch=?", (app, version, arch)).fetchone()
            return dict(row) if row else None

    def list_package_artifacts(self, app: Optional[str] = None, version: Optional[str] = None, limit: int = DEFAULT_PAGE_SIZE) -> list[dict]:
        with self._lock:
            clauses = []
            params: list[Any] = []
            if app:
                clauses.append("app=?")
                params.append(app)
            if version:
                clauses.append("version=?")
                params.append(version)
            query = "SELECT * FROM ez_pull_package_artifacts" + (" WHERE " + " AND ".join(clauses) if clauses else "")
            rows = self.db.execute(query, params).fetchall()
            items = [{**dict(row), "metadata": json.loads(row["metadata"])} for row in rows]
            for item in items:
                item["model_sha256"] = item["metadata"].get("model_sha256", "")
                item["scene_gate_model_sha256"] = item["metadata"].get("scene_gate_model_sha256", "")
            grouped: dict[str, list[dict]] = defaultdict(list)
            for item in items:
                grouped[str(item.get("app") or "")].append(item)
            ordered = []
            for app_name in sorted(grouped):
                ordered.extend(sorted(grouped[app_name], key=lambda item: (version_key(str(item.get("version") or "")), str(item.get("arch") or "")), reverse=True))
            return ordered[:max(1, min(int(limit), MAX_PAGE_SIZE))]

    def maintenance_once(self, retention_days: int = 30) -> dict:
        cutoff = now_ms() - max(1, int(retention_days)) * 86400 * 1000
        edge_stale_cutoff = now_ms() - EDGE_OFFLINE_TIMEOUT_MS
        relay_stale_cutoff = now_ms() - RELAY_OFFLINE_TIMEOUT_MS
        with self._lock, self.db:
            events = self.db.execute("DELETE FROM ez_pull_deployment_events WHERE created_at<?", (cutoff,)).rowcount
            audit = self.db.execute("DELETE FROM ez_pull_audit_events WHERE created_at<?", (cutoff,)).rowcount
            edges_offline = self.db.execute(
                "UPDATE ez_pull_edges SET status='OFFLINE' WHERE (status IS NULL OR status<>'OFFLINE') AND last_seen<?",
                (edge_stale_cutoff,),
            ).rowcount
            relays_offline = self.db.execute(
                "UPDATE ez_pull_relays SET sync_status='OFFLINE', sync_package='' WHERE (sync_status IS NULL OR sync_status<>'OFFLINE') AND last_seen<?",
                (relay_stale_cutoff,),
            ).rowcount
            return {
                "events": events,
                "audit": audit,
                "edges_offline": edges_offline,
                "relays_offline": relays_offline,
            }

    def consume_request_id(self, request_id: str, node_id: str, ttl_seconds: int = REQUEST_ID_TTL_SECONDS) -> bool:
        now = now_ms()
        with self._lock, self.db:
            self.db.execute("DELETE FROM ez_pull_signed_requests WHERE expires_at<=?", (now,))
            try:
                self.db.execute("INSERT INTO ez_pull_signed_requests(request_id,node_id,expires_at) VALUES(?,?,?)", (request_id, node_id, now + ttl_seconds * 1000))
                return True
            except self.db.integrity_error():
                return False

    def is_known_relay(self, relay_id: str) -> bool:
        with self._lock:
            return self.db.execute("SELECT 1 FROM ez_pull_relays WHERE id=?", (relay_id,)).fetchone() is not None

    def audit(self, action: str, actor: str, payload: Optional[dict] = None) -> None:
        with self._lock, self.db:
            self.db.execute("INSERT INTO ez_pull_audit_events(id,action,actor,payload,created_at) VALUES(?,?,?,?,?)", (str(uuid.uuid4()), action, actor, json.dumps(payload or {}), now_ms()))

    def list_audit(self, limit: int = DEFAULT_PAGE_SIZE, created_before: Optional[int] = None, created_after: Optional[int] = None) -> list[dict]:
        with self._lock:
            clauses, params = [], []
            if created_before is not None:
                clauses.append("created_at<?"); params.append(int(created_before))
            if created_after is not None:
                clauses.append("created_at>?"); params.append(int(created_after))
            query = "SELECT * FROM ez_pull_audit_events" + (" WHERE " + " AND ".join(clauses) if clauses else "") + " ORDER BY created_at DESC LIMIT ?"
            params.append(max(1, min(int(limit), MAX_PAGE_SIZE)))
            return [dict(r) for r in self.db.execute(query, params).fetchall()]

    def upsert_source(self, source: dict) -> str:
        source_id = source.get("id") or str(uuid.uuid4())
        generic_url = str(source.get("url") or "").strip()
        amd64_url = str(source.get("amd64_url") or "").strip() or None
        arm64_url = str(source.get("arm64_url") or "").strip() or None
        if not generic_url and not amd64_url and not arm64_url:
            raise ValueError("url or architecture-specific URL is required")
        with self._lock, self.db:
            existing = self.db.execute("SELECT secret,enabled FROM ez_pull_package_sources WHERE id=?", (source_id,)).fetchone()
            provided_secret = source.get("secret")
            if existing and provided_secret in (None, ""):
                secret = existing[0]
            else:
                secret = provided_secret
            enabled = int(bool(source.get("enabled", existing[1] if existing else True)))
            self.db.execute("INSERT INTO ez_pull_package_sources(id,name,url,amd64_url,arm64_url,auth_type,username,secret,enabled,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,url=excluded.url,amd64_url=excluded.amd64_url,arm64_url=excluded.arm64_url,auth_type=excluded.auth_type,username=excluded.username,secret=excluded.secret,enabled=excluded.enabled,updated_at=excluded.updated_at", (source_id, source.get("name", source_id), generic_url, amd64_url, arm64_url, source.get("auth_type", "none"), source.get("username"), secret, enabled, now_ms(), now_ms()))
        return source_id

    def list_sources(self, include_secret: bool = False) -> list[dict]:
        with self._lock:
            rows = [dict(r) for r in self.db.execute("SELECT * FROM ez_pull_package_sources ORDER BY name").fetchall()]
            if not include_secret:
                for row in rows:
                    row["has_secret"] = bool(row.pop("secret", None))
            return rows

    def get_source(self, source_id: str, include_secret: bool = False) -> Optional[dict]:
        with self._lock:
            row = self.db.execute("SELECT * FROM ez_pull_package_sources WHERE id=?", (source_id,)).fetchone()
            if not row:
                return None
            result = dict(row)
            if not include_secret:
                result["has_secret"] = bool(result.pop("secret", None))
            return result

    def update_source_sync(self, source_id: str, status: str, error: str = "") -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE ez_pull_package_sources SET last_sync_at=?,last_sync_status=?,last_sync_error=? WHERE id=?", (now_ms(), str(status or "UNKNOWN").upper()[:32], str(error or "")[:1000], source_id))

    def delete_source(self, source_id: str) -> None:
        with self._lock, self.db:
            if self.db.execute("SELECT 1 FROM ez_pull_relay_group_sources WHERE source_id=? LIMIT 1", (source_id,)).fetchone():
                raise ValueError("source is still used by a relay group; disable it or remove the group binding first")
            self.db.execute("DELETE FROM ez_pull_package_sources WHERE id=?", (source_id,))

    def list_deployments(self, edge_id: Optional[str] = None, limit: int = DEFAULT_PAGE_SIZE, relay_id: Optional[str] = None, created_before: Optional[int] = None, created_after: Optional[int] = None) -> list[dict]:
        with self._lock:
            query = "SELECT * FROM ez_pull_deployment_events"
            params: list[Any] = []
            clauses: list[str] = []
            if edge_id:
                clauses.append("edge_id=?")
                params.append(edge_id)
            if relay_id:
                clauses.append("relay_id=?"); params.append(relay_id)
            if created_before is not None:
                clauses.append("created_at<?"); params.append(int(created_before))
            if created_after is not None:
                clauses.append("created_at>?"); params.append(int(created_after))
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            query += " ORDER BY created_at DESC LIMIT ?"
            params.append(max(1, min(int(limit), MAX_PAGE_SIZE)))
            rows = self.db.execute(query, params).fetchall()
            return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    def touch_relay(self, relay_id: str, sync_status: Optional[str] = None, sync_package: Optional[str] = None) -> None:
        with self._lock, self.db:
            if sync_status is None:
                self.db.execute("UPDATE ez_pull_relays SET last_seen=? WHERE id=?", (now_ms(), relay_id))
            else:
                self.db.execute(
                    "UPDATE ez_pull_relays SET last_seen=?,sync_status=?,sync_package=? WHERE id=?",
                    (now_ms(), str(sync_status).upper()[:32], str(sync_package or "")[:256], relay_id),
                )

    def put_snapshot(self, edge_id: str, relay_id: str, payload: dict) -> None:
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO ez_pull_telemetry_snapshots(edge_id,relay_id,payload,updated_at,pending) VALUES(?,?,?,?,1) "
                "ON CONFLICT(edge_id) DO UPDATE SET relay_id=excluded.relay_id,payload=excluded.payload,updated_at=excluded.updated_at,pending=1",
                (edge_id, relay_id, json.dumps(payload), now_ms()),
            )
            self.db.execute(
                "UPDATE ez_pull_edges SET last_seen=?,current_version=?,target_version=?,status=? WHERE id=?",
                (now_ms(), payload.get("current_version"), payload.get("target_version"), payload.get("status"), edge_id),
            )
            if "env_content" in payload:
                row = self.db.execute("SELECT metadata FROM ez_pull_edges WHERE id=?", (edge_id,)).fetchone()
                if row:
                    try:
                        metadata = json.loads(row[0] or "{}")
                    except (TypeError, ValueError):
                        metadata = {}
                    metadata["env_content"] = str(payload.get("env_content") or "")[:65536]
                    metadata["env_updated_at"] = now_ms()
                    self.db.execute(
                        "UPDATE ez_pull_edges SET metadata=? WHERE id=?",
                        (json.dumps(metadata, ensure_ascii=False), edge_id),
                    )

    def put_event(self, relay_id: str, edge_id: str, seq: int, event_type: str, payload: dict, event_id: Optional[str] = None) -> None:
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO ez_pull_deployment_events(id,relay_id,edge_id,seq,event_type,payload,created_at) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(relay_id,edge_id,seq) DO NOTHING",
                (event_id or str(uuid.uuid4()), relay_id, edge_id, seq, event_type, json.dumps(payload), now_ms()),
            )

    def pending_snapshots(self, relay_id: str) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT payload FROM ez_pull_telemetry_snapshots WHERE relay_id=? AND pending=1 ORDER BY updated_at LIMIT ?", (relay_id, MAX_PAGE_SIZE)).fetchall()
            return [json.loads(row[0]) for row in rows]

    def mark_snapshots_delivered(self, edge_ids: Iterable[str]) -> None:
        ids = [str(item) for item in edge_ids if item]
        if not ids:
            return
        with self._lock, self.db:
            self.db.executemany("UPDATE ez_pull_telemetry_snapshots SET pending=0,last_attempt_at=? WHERE edge_id=?", [(now_ms(), edge_id) for edge_id in ids])

    def delete_events(self, relay_id: str, event_ids: Iterable[str]) -> int:
        ids = [str(item) for item in event_ids if item]
        if not ids:
            return 0
        with self._lock, self.db:
            self.db.executemany("DELETE FROM ez_pull_deployment_events WHERE relay_id=? AND id=?", [(relay_id, item) for item in ids])
            return len(ids)

    def pending_events(self, relay_id: str, limit: int = MAX_TELEMETRY_EVENTS) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM ez_pull_deployment_events WHERE relay_id=? ORDER BY created_at LIMIT ?", (relay_id, min(limit, MAX_TELEMETRY_EVENTS))).fetchall()
            return [{"id": row["id"], "edge_id": row["edge_id"], "seq": row["seq"], "type": row["event_type"], "payload": json.loads(row["payload"]), "created_at": row["created_at"]} for row in rows]

    def record_telemetry_batch(self, batch_id: str, relay_id: str, payload_sha256: str, response: dict) -> None:
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO ez_pull_telemetry_batches(batch_id,relay_id,payload_sha256,response,created_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(batch_id) DO UPDATE SET relay_id=excluded.relay_id,payload_sha256=excluded.payload_sha256,response=excluded.response,created_at=excluded.created_at",
                (batch_id, relay_id, payload_sha256, json.dumps(response), now_ms()),
            )

    def get_telemetry_batch(self, batch_id: str) -> Optional[dict]:
        with self._lock:
            row = self.db.execute("SELECT * FROM ez_pull_telemetry_batches WHERE batch_id=?", (batch_id,)).fetchone()
            return dict(row) if row else None

    def next_relay_event_seq(self, edge_id: str, requested: Optional[int] = None) -> int:
        """Allocate a relay-local monotonic event sequence that survives restart."""
        with self._lock, self.db:
            row = self.db.execute("SELECT seq FROM ez_pull_relay_event_cursors WHERE edge_id=?", (edge_id,)).fetchone()
            current = int(row[0]) if row else now_ms() * 1000
            candidate = int(requested or 0)
            seq = max(current + 1, candidate)
            self.db.execute(
                "INSERT INTO ez_pull_relay_event_cursors(edge_id,seq) VALUES(?,?) ON CONFLICT(edge_id) DO UPDATE SET seq=excluded.seq",
                (edge_id, seq),
            )
            return seq

    def list_edges(self) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM ez_pull_edges ORDER BY id").fetchall()
            result = []
            for row in rows:
                item = dict(row)
                try:
                    item["metadata"] = json.loads(item.get("metadata") or "{}")
                except (TypeError, ValueError):
                    item["metadata"] = {}
                item["metadata"].pop("env_content", None)
                result.append(item)
            return result

    def get_edge(self, edge_id: str, include_sensitive: bool = False) -> Optional[dict]:
        with self._lock:
            row = self.db.execute("SELECT * FROM ez_pull_edges WHERE id=?", (edge_id,)).fetchone()
            if not row:
                return None
            item = dict(row)
            try:
                item["metadata"] = json.loads(item.get("metadata") or "{}")
            except (TypeError, ValueError):
                item["metadata"] = {}
            if not include_sensitive:
                item["metadata"].pop("env_content", None)
            return item

    def update_edge_metadata(self, edge_id: str, updates: dict) -> None:
        with self._lock, self.db:
            row = self.db.execute("SELECT metadata FROM ez_pull_edges WHERE id=?", (edge_id,)).fetchone()
            if not row:
                return
            try:
                metadata = json.loads(row[0] or "{}")
            except (TypeError, ValueError):
                metadata = {}
            metadata.update(updates or {})
            self.db.execute("UPDATE ez_pull_edges SET metadata=? WHERE id=?", (json.dumps(metadata, ensure_ascii=False), edge_id))

    def delete_edge(self, edge_id: str) -> int:
        with self._lock, self.db:
            if not self.db.execute("SELECT 1 FROM ez_pull_edges WHERE id=?", (edge_id,)).fetchone():
                return 0
            self._delete_edge_rows(edge_id)
            return 1

    def purge_offline_edges(self) -> dict:
        cutoff = now_ms() - EDGE_OFFLINE_TIMEOUT_MS
        with self._lock, self.db:
            rows = self.db.execute(
                "SELECT id FROM ez_pull_edges WHERE status='OFFLINE' OR last_seen<?",
                (cutoff,),
            ).fetchall()
            edge_ids = [str(row["id"]) for row in rows]
            for edge_id in edge_ids:
                self._delete_edge_rows(edge_id)
            return {"deleted": len(edge_ids), "ids": edge_ids}

    def _delete_edge_rows(self, edge_id: str) -> None:
        self.db.execute("DELETE FROM ez_pull_telemetry_snapshots WHERE edge_id=?", (edge_id,))
        self.db.execute("DELETE FROM ez_pull_deployment_events WHERE edge_id=?", (edge_id,))
        self.db.execute("DELETE FROM ez_pull_relay_event_cursors WHERE edge_id=?", (edge_id,))
        self.db.execute("DELETE FROM ez_pull_commands WHERE edge_id=?", (edge_id,))
        self.db.execute("DELETE FROM ez_pull_signed_requests WHERE node_id=?", (edge_id,))
        self.db.execute("DELETE FROM ez_pull_edges WHERE id=?", (edge_id,))
        self.db.execute(
            "INSERT INTO ez_pull_retired_nodes(node_id,kind,retired_at) VALUES(?,?,?) "
            "ON CONFLICT(node_id,kind) DO UPDATE SET retired_at=excluded.retired_at",
            (edge_id, "edge", now_ms()),
        )

    def retire_node(self, node_id: str, kind: str) -> None:
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO ez_pull_retired_nodes(node_id,kind,retired_at) VALUES(?,?,?) "
                "ON CONFLICT(node_id,kind) DO UPDATE SET retired_at=excluded.retired_at",
                (node_id, kind, now_ms()),
            )

    def unretire_node(self, node_id: str) -> bool:
        with self._lock, self.db:
            cursor = self.db.execute("DELETE FROM ez_pull_retired_nodes WHERE node_id=?", (node_id,))
            return bool(cursor.rowcount)

    def is_retired(self, node_id: str) -> bool:
        with self._lock:
            return self.db.execute("SELECT 1 FROM ez_pull_retired_nodes WHERE node_id=? LIMIT 1", (node_id,)).fetchone() is not None

    def list_retired_nodes(self, kind: Optional[str] = None) -> list[dict]:
        with self._lock:
            if kind:
                rows = self.db.execute("SELECT * FROM ez_pull_retired_nodes WHERE kind=? ORDER BY retired_at DESC", (kind,)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM ez_pull_retired_nodes ORDER BY retired_at DESC").fetchall()
            return [dict(row) for row in rows]

    def list_relays(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM ez_pull_relays ORDER BY id").fetchall()]

    def get_relay(self, relay_id: str) -> Optional[dict]:
        with self._lock:
            row = self.db.execute("SELECT * FROM ez_pull_relays WHERE id=?", (relay_id,)).fetchone()
            return dict(row) if row else None

    def add_command(self, relay_id: str, edge_id: Optional[str], command: str, payload: Optional[dict] = None) -> str:
        command_id = str(uuid.uuid4())
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO ez_pull_commands(id,relay_id,edge_id,command,payload,created_at) VALUES(?,?,?,?,?,?)",
                (command_id, relay_id, edge_id, command, json.dumps(payload or {}), now_ms()),
            )
        return command_id

    def pending_commands(self, relay_id: str) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM ez_pull_commands WHERE relay_id=? AND status='PENDING' ORDER BY created_at", (relay_id,)).fetchall()
            return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    def get_command(self, command_id: str) -> Optional[dict]:
        with self._lock:
            row = self.db.execute("SELECT * FROM ez_pull_commands WHERE id=?", (command_id,)).fetchone()
            if not row:
                return None
            item = dict(row)
            item["payload"] = json.loads(item.get("payload") or "{}")
            item["result"] = json.loads(item.get("result") or "{}")
            return item

    def ack_command(self, command_id: str, status: str, result: Optional[dict] = None) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE ez_pull_commands SET status=?,updated_at=?,result=? WHERE id=?", (str(status or "ACKED").upper(), now_ms(), json.dumps(result or {}, ensure_ascii=False), command_id))

    def ingest_batch_detailed(self, relay_id: str, batch: dict, payload_sha256: str = "") -> dict:
        """Ingest an aggregated relay batch idempotently and return explicit acknowledgements."""
        batch_id = str(batch.get("batch_id") or "")
        if not batch_id:
            batch_id = "legacy-" + hashlib.sha256(json_bytes(batch)).hexdigest()
        previous = self.get_telemetry_batch(batch_id)
        if previous:
            response = json.loads(previous["response"])
            if payload_sha256 and previous["payload_sha256"] != payload_sha256:
                raise ValueError("batch_id was reused with a different payload")
            return response
        snapshots = batch.get("snapshots") or []
        events = batch.get("events") or []
        if len(events) > MAX_TELEMETRY_EVENTS:
            raise ValueError("telemetry batch item limit exceeded")
        acknowledged_event_ids = []
        event_ids = []
        with self._lock, self.db:
            for snapshot in snapshots:
                edge_id = snapshot.get("edge_id")
                if edge_id:
                    self.put_snapshot(edge_id, relay_id, snapshot)
            for event in events:
                edge_id = event.get("edge_id", "")
                seq = int(event.get("seq", 0))
                event_id = str(event.get("id") or f"{relay_id}:{edge_id}:{seq}")
                event_ids.append(event_id)
                self.put_event(relay_id, edge_id, seq, event.get("type", "UNKNOWN"), event.get("payload") or {}, event_id)
                acknowledged_event_ids.append(event_id)
        response = {
            "acknowledged_events": len(acknowledged_event_ids),
            "acknowledged_event_ids": acknowledged_event_ids,
            "acknowledged_ranges": [],
            "missing_ranges": [],
            "server_time": now_ms(),
            "retry_after": 0,
        }
        self.record_telemetry_batch(batch_id, relay_id, payload_sha256, response)
        return response

    def ingest_batch(self, relay_id: str, batch: dict) -> int:
        return int(self.ingest_batch_detailed(relay_id, batch).get("acknowledged_events", 0))



