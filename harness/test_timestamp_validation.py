"""A malformed timestamp must be an error, not an empty result.

SQLite compares timestamps as strings, so `changed_since='yesterday'` silently
matched nothing: a delta sync answered "nothing changed" for a typo.
"""
import telemetry_test_support
import os
import unittest

from memcore import client, recall
from memcore.write_support import MemCoreError
from tmp_support import mkdtemp


class TimestampValidationTests(unittest.TestCase):
    def setUp(self):
        self.db = os.path.join(mkdtemp(self, prefix="memcore_ts_"), "memory.db")
        self.mc = client.MemCore(db_path=self.db, project="p", agent="a")
        self.addCleanup(self.mc.close)
        self.mid = self.mc.remember("timestamp probe fact about wal", memory_type="fact")

    def test_garbage_changed_since_is_rejected(self):
        with self.assertRaises(MemCoreError):
            self.mc.search("probe", changed_since="yesterday")

    def test_garbage_as_of_is_rejected(self):
        with self.assertRaises(MemCoreError):
            self.mc.search("probe", as_of="not-a-date")
        with self.assertRaises(MemCoreError):
            self.mc.search("probe", as_of="2026-13-45T99:99:99Z")

    def test_version_at_rejects_garbage(self):
        with self.assertRaises(MemCoreError):
            recall.version_at(self.mc.conn, self.mid, self.mc.agent, "yesterday")

    def test_valid_timestamps_still_work(self):
        self.assertTrue(self.mc.search("probe", changed_since="2026-01-01T00:00:00Z"))
        self.assertTrue(self.mc.search("probe", changed_since="2026-01-01 00:00:00"))
        self.assertIsNotNone(
            recall.version_at(self.mc.conn, self.mid, self.mc.agent, "2999-01-01T00:00:00Z"))


if __name__ == "__main__":
    unittest.main()
