from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ez_pull import db as db_module
from ez_pull.db import DBIntegrityError, PostgresDB


class FakeError(Exception):
    pass


class IntegrityError(FakeError):
    """Name matches the exception psycopg reports for constraint violations."""


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows: list[tuple] = []
        self.description = None

    def execute(self, sql, params=()):
        self.conn.executed.append((sql, tuple(params)))
        if self.conn.dead:
            raise FakeError("the connection is closed")
        if self.conn.fail_next_execute:
            self.conn.fail_next_execute = False
            self.conn.dead = True
            raise FakeError("server closed the connection unexpectedly")
        if self.conn.raise_integrity:
            self.conn.raise_integrity = False
            raise IntegrityError("duplicate key value violates unique constraint")
        if sql.lstrip().upper().startswith("SELECT"):
            self.rows = [("public",)] if "current_schema()" in sql else list(self.conn.rows)
            self.description = [("value",)]

    def executemany(self, sql, seq):
        self.conn.executed.append((sql, tuple(tuple(item) for item in seq)))
        if self.conn.dead:
            raise FakeError("the connection is closed")

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)

    def close(self):
        return None


class FakeConnection:
    def __init__(self):
        self.dead = False
        self.closed = False
        self.commits = 0
        self.rollbacks = 0
        self.executed: list[tuple] = []
        self.rows = [(1,)]
        self.fail_next_execute = False
        self.raise_integrity = False

    @property
    def broken(self):
        return self.dead

    def cursor(self):
        if self.dead:
            raise FakeError("the connection is closed")
        return FakeCursor(self)

    def commit(self):
        if self.dead:
            raise FakeError("the connection is closed")
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class PostgresDBConnectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.connections: list[FakeConnection] = []

        def connect(dsn):
            conn = FakeConnection()
            self.connections.append(conn)
            return conn

        self.connect = connect
        patcher = mock.patch.object(db_module, "_pg_connect", connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = PostgresDB("postgresql://user:pass@db/app")

    @property
    def conn(self) -> FakeConnection:
        return self.connections[-1]

    def test_read_outside_transaction_commits_immediately(self) -> None:
        row = self.db.execute("SELECT 1").fetchone()
        self.assertEqual(row[0], 1)
        self.assertEqual(self.conn.commits, 1)

    def test_closed_connection_is_reestablished(self) -> None:
        self.conn.dead = True
        row = self.db.execute("SELECT 1").fetchone()
        self.assertEqual(row[0], 1)
        self.assertEqual(len(self.connections), 2)
        self.assertEqual(self.conn.commits, 1)

    def test_statement_retried_once_after_connection_loss(self) -> None:
        self.conn.fail_next_execute = True
        row = self.db.execute("SELECT 1").fetchone()
        self.assertEqual(row[0], 1)
        self.assertEqual(len(self.connections), 2)
        self.assertTrue(self.connections[0].closed)
        self.assertEqual(self.conn.commits, 1)

    def test_connection_loss_inside_transaction_is_not_retried(self) -> None:
        conn = self.conn
        with self.assertRaises(FakeError):
            with self.db:
                conn.fail_next_execute = True
                self.db.execute("INSERT INTO t VALUES(1)")
        self.assertEqual(len(self.connections), 1)

    def test_transaction_commits_only_on_exit(self) -> None:
        with self.db:
            self.db.execute("INSERT INTO t VALUES(1)")
            self.db.execute("INSERT INTO t VALUES(2)")
            self.assertEqual(self.conn.commits, 0)
        self.assertEqual(self.conn.commits, 1)

    def test_transaction_rolls_back_on_exception(self) -> None:
        with self.assertRaises(RuntimeError):
            with self.db:
                self.db.execute("INSERT INTO t VALUES(1)")
                raise RuntimeError("boom")
        self.assertEqual(self.conn.commits, 0)
        self.assertEqual(self.conn.rollbacks, 1)

    def test_integrity_error_is_mapped_and_transaction_rolled_back(self) -> None:
        with self.assertRaises(DBIntegrityError):
            with self.db:
                self.conn.raise_integrity = True
                self.db.execute("INSERT INTO t VALUES(1)")
        self.assertEqual(self.conn.rollbacks, 1)

    def test_search_path_survives_reconnect(self) -> None:
        with self.db.migration():
            pass
        self.assertEqual(self.db._search_path, '"public"')
        self.conn.dead = True
        self.db.execute("SELECT 1")
        self.assertIn(
            ('SET search_path TO "public", pg_temp', ()),
            self.conn.executed,
        )

    def test_use_after_close_raises_instead_of_reconnecting(self) -> None:
        self.db.close()
        with self.assertRaises(RuntimeError):
            self.db.execute("SELECT 1")
        self.assertEqual(len(self.connections), 1)


if __name__ == "__main__":
    unittest.main()
