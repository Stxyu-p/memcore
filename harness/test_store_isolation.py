"""The harness must never write to the user's live store.

Historical bug: before `_client()` honoured `MEMCORE_DB_PATH`, test_mcp_security
created projects `p` / `new-project` and agents `spoofed-agent` / `bound-agent`
inside the real ~/.memcore/memory.db, and nothing noticed for weeks.
"""
import os
import unittest
from unittest.mock import patch

from memcore import client, store
from tmp_support import mkdtemp

HARNESS = os.path.dirname(os.path.abspath(__file__))
CLIENT_CTORS = ("MemCore(", "mcp_server._client(")
ISOLATION_MARKERS = ("MEMCORE_DB_PATH", "telemetry_test_support")


class DefaultStorePathTest(unittest.TestCase):
    def test_env_pins_the_store(self):
        pinned = os.path.join(mkdtemp(self, prefix="memcore_isolation_"), "memory.db")
        conn = store.open_store(pinned)
        conn.execute("INSERT INTO agent (id, name, profile_key) VALUES ('agent-t', 't', 't')")
        conn.commit()
        conn.close()
        with patch.dict(os.environ, {"MEMCORE_DB_PATH": pinned}):
            self.assertEqual(store.default_db_path(), pinned)
            with client.MemCore(auto_provision=False) as mc:
                self.assertEqual(mc.db_path, pinned)

    def test_falls_back_to_the_user_store(self):
        with patch.dict(os.environ):
            os.environ.pop("MEMCORE_DB_PATH", None)
            self.assertTrue(
                store.default_db_path().endswith(os.path.join(".memcore", "memory.db")),
                store.default_db_path(),
            )

    def test_every_test_that_builds_a_client_pins_a_store(self):
        offenders = []
        for name in sorted(os.listdir(HARNESS)):
            if not (name.startswith("test_") and name.endswith(".py")):
                continue
            with open(os.path.join(HARNESS, name), encoding="utf-8") as fh:
                src = fh.read()
            if any(ctor in src for ctor in CLIENT_CTORS) and not any(
                marker in src for marker in ISOLATION_MARKERS
            ):
                offenders.append(name)
        self.assertEqual(offenders, [], "these tests would write to the live ~/.memcore store")


if __name__ == "__main__":
    unittest.main()
