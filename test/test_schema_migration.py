from __future__ import annotations

import sqlite3
import sys
from contextlib import closing
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ez_pull.db import SQLiteDB
from ez_pull.store import Store

EXPECTED_TABLES = {
    "ez_pull_relays",
    "ez_pull_edges",
    "ez_pull_desired_releases",
    "ez_pull_telemetry_snapshots",
    "ez_pull_deployment_events",
    "ez_pull_relay_event_cursors",
    "ez_pull_commands",
    "ez_pull_package_artifacts",
    "ez_pull_audit_events",
    "ez_pull_signed_requests",
    "ez_pull_retired_nodes",
    "ez_pull_telemetry_batches",
    "ez_pull_package_sources",
    "ez_pull_relay_groups",
    "ez_pull_relay_group_sources",
    "ez_pull_relay_group_policies",
    "ez_pull_relay_group_policy_sources",
    "ez_pull_targeted_releases",
    "ez_pull_targeted_release_groups",
}

EXPECTED_INDEXES = {
    "idx_deployment_events_relay_created",
    "idx_deployment_events_edge_created",
    "idx_audit_events_created",
    "idx_edges_relay_status_seen",
    "idx_signed_requests_expires",
    "idx_relays_group",
    "idx_group_sources_source",
    "idx_group_policies_app",
    "idx_group_policy_sources_source",
    "idx_targeted_releases_app",
    "idx_targeted_release_groups_group",
}


def _tables(conn):
    return {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )}


def _indexes(conn):
    return {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
    )}


class SchemaMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.db"

    def _open(self):
        store = Store(str(self.path))
        self.addCleanup(store.db.close)
        return store

    def _seed(self, store):
        store.register_relay("r1", "relay", "https://relay.invalid", {"relay_token": "secret"})
        store.register_edge("e1", "r1", "edge", "arm64", {"sentinel": "设备"})
        source_id = store.upsert_source({"id": "s1", "name": "source", "url": "https://source.invalid/a.tar"})
        store.update_source_sync(source_id, "OK")
        store.upsert_relay_group({"id": "g1", "name": "factory", "source_ids": [source_id]})
        store.assign_relay_group("r1", "g1")
        store.upsert_group_policy("g1", {"app": "demo", "source_ids": [source_id]})
        store.upsert_package_artifact("demo", "1.2.3", "arm64", "demo/a.tar", "a" * 64, 123, source_id)
        store.upsert_targeted_release("demo", "1.2.3", ["g1"], {"sentinel": True}, "target-1")
        store.put_snapshot("e1", "r1", {"edge_id": "e1", "status": "ONLINE", "sentinel": "queued"})
        store.put_event("r1", "e1", 41, "ACTIVE", {"sentinel": "event"}, "event-1")
        store.add_command("r1", "e1", "restart", {"sentinel": "command"})
        store.audit("schema.test", "tester", {"sentinel": "audit"})
        store.consume_request_id("request-1", "r1")
        store.retire_node("retired-1", "edge")

    def test_new_database_creates_only_core_tables_and_indexes(self):
        store = self._open()
        self.assertEqual(_tables(store.db.conn), EXPECTED_TABLES)
        self.assertTrue(EXPECTED_INDEXES <= _indexes(store.db.conn))
        # SaaS-only tables must never be created.
        self.assertNotIn("ez_pull_licenses", _tables(store.db.conn))
        self.assertNotIn("ez_pull_watch_ota_packages", _tables(store.db.conn))

    def test_core_data_survives_restart(self):
        store = self._open()
        self._seed(store)
        store.close()
        store = self._open()
        self.assertEqual(store.get_relay("r1")["name"], "relay")
        self.assertEqual(store.get_edge("e1")["arch"], "arm64")
        self.assertEqual(store.pending_snapshots("r1")[0]["sentinel"], "queued")
        self.assertEqual(store.pending_events("r1")[0]["type"], "ACTIVE")
        self.assertEqual(store.pending_commands("r1")[0]["command"], "restart")
        self.assertTrue(any(item["action"] == "schema.test" for item in store.list_audit()))
        self.assertEqual(store.desired_for_relay("r1")[0]["app"], "demo")

    def test_mismatched_required_columns_are_rejected_before_schema_writes(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("CREATE TABLE ez_pull_relays(id TEXT PRIMARY KEY, name TEXT NOT NULL)")
            conn.commit()
        with self.assertRaisesRegex(RuntimeError, "ez_pull_relays"):
            Store(str(self.path))
        with closing(sqlite3.connect(self.path)) as conn, conn:
            self.assertEqual(_tables(conn), {"ez_pull_relays"})
            self.assertEqual(
                [row[1] for row in conn.execute("PRAGMA table_info(ez_pull_relays)")],
                ["id", "name"],
            )

    def test_unknown_and_legacy_named_tables_are_left_untouched(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("CREATE TABLE relays(id TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO relays VALUES('legacy')")
            conn.execute("CREATE TABLE external_business_table(id INTEGER)")
            conn.commit()
        store = self._open()
        tables = _tables(store.db.conn)
        self.assertIn("relays", tables)
        self.assertIn("external_business_table", tables)
        self.assertIn("ez_pull_relays", tables)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            self.assertEqual(conn.execute("SELECT id FROM relays").fetchall(), [("legacy",)])

    def test_store_constructor_closes_database_on_schema_failure(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("CREATE TABLE ez_pull_edges(id TEXT PRIMARY KEY)")
            conn.commit()
        opened = []
        original_init = SQLiteDB.__init__

        def capture(db, path):
            original_init(db, path)
            opened.append(db)

        with mock.patch.object(SQLiteDB, "__init__", capture):
            with self.assertRaises(RuntimeError):
                Store(str(self.path))
        self.assertTrue(opened)
        # sqlite3 allows a second connection after a failed constructor closed its own.
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("SELECT 1")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
