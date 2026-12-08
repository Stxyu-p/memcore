"""File-backed SQLite migration regressions."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

from memcore import store


class TestFileBackedMigration(unittest.TestCase):
    def test_retired_decision_fts_migration_does_not_need_disk_temp_store(self):
        """Dropping the retired external-content FTS5 table must work on file DBs."""
        with tempfile.TemporaryDirectory(prefix="memcore_migration_") as tmpdir:
            db_path = os.path.join(tmpdir, "memory.db")
            conn = sqlite3.connect(db_path, timeout=10)
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA busy_timeout = 5000")

                original_temp_store = conn.execute("PRAGMA temp_store").fetchone()[0]
                store.apply_migrations(conn)

                self.assertEqual(conn.execute("PRAGMA temp_store").fetchone()[0], original_temp_store)
                self.assertFalse(store._table_exists(conn, "decision_fts"))
            finally:
                conn.close()

    def test_migration_refuses_to_reset_a_populated_temp_schema(self):
        """The migration must preserve caller-owned temporary objects."""
        with tempfile.TemporaryDirectory(prefix="memcore_temp_schema_") as tmpdir:
            db_path = os.path.join(tmpdir, "memory.db")
            conn = sqlite3.connect(db_path, timeout=10)
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA busy_timeout = 5000")

                migrations = store.MIGRATIONS
                try:
                    store.MIGRATIONS = migrations[:-1]
                    store.apply_migrations(conn)
                finally:
                    store.MIGRATIONS = migrations

                conn.execute("CREATE TEMP TABLE caller_temp (value TEXT)")
                conn.execute("INSERT INTO caller_temp VALUES ('preserve-me')")
                conn.commit()
                original_temp_store = conn.execute("PRAGMA temp_store").fetchone()[0]

                with self.assertRaisesRegex(
                    store.StoreError, "migration 0025 requires an unused SQLite temp schema"
                ):
                    store.apply_migrations(conn)

                self.assertEqual(
                    conn.execute("SELECT value FROM caller_temp").fetchone()[0],
                    "preserve-me",
                )
                self.assertEqual(conn.execute("PRAGMA temp_store").fetchone()[0], original_temp_store)
                self.assertTrue(store._table_exists(conn, "decision_fts"))
                self.assertFalse(conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = '0025_drop_decision_tables'"
                ).fetchone())
            finally:
                conn.close()
