from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BUILDER = ROOT / "scripts" / "build-ez-pull-single.py"


def _load_builder():
    spec = importlib.util.spec_from_file_location("build_ez_pull_single", BUILDER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SingleBuildTests(unittest.TestCase):
    def test_build_compiles_and_has_no_external_dependencies(self) -> None:
        builder = _load_builder()
        source = builder.build()
        compile(source, "ez_pull.py", "exec")

        for token in ("import boto3", "import psycopg", "import cryptography", "import jinja2", "import requests"):
            self.assertNotIn(token, source)

        self.assertIn("def run_relay(", source)
        self.assertIn("def run_edge(", source)
        self.assertNotIn("def run_server(", source)
        self.assertNotIn("class PostgresDB", source)

    def test_built_store_persists_snapshots_events_and_cursor_across_restart(self) -> None:
        source = _load_builder().build()
        # Execute the actual generated artifact without invoking its CLI/main.
        namespace = {"__name__": "ez_pull_single_persistence_test"}
        exec(compile(source, "ez-pull-single.py", "exec"), namespace)
        store_type = namespace["Store"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "relay.db"
            store = store_type(str(path))
            try:
                store.put_snapshot("e1", "r1", {"edge_id": "e1", "status": "ONLINE", "sentinel": "queued"})
                store.put_snapshot("delivered", "r1", {"edge_id": "delivered"})
                store.mark_snapshots_delivered(["delivered"])
                first_seq = store.next_relay_event_seq("e1")
                store.put_event("r1", "e1", first_seq, "ACTIVE", {"sentinel": "event"}, "event-1")
            finally:
                store.close()
            for restart in range(2):
                with self.subTest(restart=restart):
                    store = store_type(str(path))
                    try:
                        self.assertEqual(store.pending_snapshots("r1"), [
                            {"edge_id": "e1", "status": "ONLINE", "sentinel": "queued"}
                        ])
                        events = store.pending_events("r1")
                        self.assertEqual([event["id"] for event in events], ["event-1"])
                        self.assertEqual(events[0]["seq"], first_seq)
                        self.assertEqual(events[0]["payload"], {"sentinel": "event"})
                        self.assertEqual(store.next_relay_event_seq("e1"), first_seq + 1 + restart)
                        tables = {row[0] for row in store.db.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )}
                        self.assertFalse(any(name.startswith("fabric_") for name in tables))
                        self.assertNotIn("ez_pull_licenses", tables)
                        self.assertNotIn("ez_pull_watch_ota_packages", tables)
                        self.assertIn("ez_pull_telemetry_batches", tables)
                        if restart:
                            store.put_snapshot("e2", "r1", {"edge_id": "e2", "status": "ONLINE"})
                            seq = store.next_relay_event_seq("e2")
                            store.put_event("r1", "e2", seq, "ACTIVE", {"new": True}, "event-2")
                            self.assertEqual(len(store.pending_snapshots("r1")), 2)
                            self.assertEqual(len(store.pending_events("r1")), 2)
                            store.mark_snapshots_delivered(["e1", "e2"])
                            self.assertEqual(store.pending_snapshots("r1"), [])
                            self.assertEqual(store.delete_events("r1", ["event-1", "event-2"]), 2)
                            self.assertEqual(store.pending_events("r1"), [])
                    finally:
                        store.close()

    def test_build_uses_sqlite_only_store(self) -> None:
        builder = _load_builder()
        source = builder.build()
        self.assertIn("PostgreSQL is not supported in the single-file relay/edge build", source)
        self.assertNotIn("PostgresDB(path)", source)


if __name__ == "__main__":
    unittest.main()
