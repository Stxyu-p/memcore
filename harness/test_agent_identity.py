"""Nobody has to name an agent: the store decides, and an explicit name wins.

The MCP server used to default to the literal agent "gamma" — a stranger's name
that is not registered in a fresh store, so all 22 tools failed with
PermissionError while the real store silently acted as that agent.
"""
import os
import unittest
from unittest.mock import patch

from memcore import client, mcp_server, store
from tmp_support import mkdtemp


class ImplicitAgentTests(unittest.TestCase):
    def setUp(self):
        self.db = os.path.join(mkdtemp(self, prefix="memcore_agent_"), "memory.db")
        self.conn = store.open_store(self.db)
        self.conn.execute("INSERT INTO project (id, name) VALUES ('proj-default', 'default')")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def _add_agent(self, name, role="owner", project="proj-default"):
        self.conn.execute(
            "INSERT INTO agent (id, name, profile_key) VALUES (?, ?, ?)",
            (f"agent-{name}", name, name))
        self.conn.execute(
            "INSERT INTO project_membership (project_id, agent_id, role) VALUES (?, ?, ?)",
            (project, f"agent-{name}", role))
        self.conn.commit()

    def test_empty_store_says_how_to_register(self):
        agent_id, error = store.implicit_agent_id(self.conn)
        self.assertIsNone(agent_id)
        self.assertIn("memcore agent add", error or "")

    def test_single_agent_is_the_implicit_identity(self):
        self._add_agent("hermes")
        self.assertEqual(store.implicit_agent_id(self.conn), ("agent-hermes", None))

    def test_several_agents_need_a_choice(self):
        self._add_agent("hermes")
        self._add_agent("second", role="member")
        agent_id, error = store.implicit_agent_id(self.conn)
        self.assertIsNone(agent_id)
        self.assertIn("pass --agent", error or "")

    def test_client_resolves_without_an_agent_argument(self):
        self._add_agent("hermes")
        with client.MemCore(db_path=self.db, auto_provision=False) as mc:
            self.assertEqual(mc.agent, "agent-hermes")

    def test_explicit_agent_still_wins(self):
        self._add_agent("hermes")
        self._add_agent("second", role="member")
        with client.MemCore(db_path=self.db, agent="agent-second", auto_provision=False) as mc:
            self.assertEqual(mc.agent, "agent-second")

    def test_mcp_client_needs_no_memcore_agent_env(self):
        self._add_agent("hermes")
        with patch.dict(os.environ, {"MEMCORE_DB_PATH": self.db}), \
                patch.object(mcp_server, "DEFAULT_AGENT", ""):
            with mcp_server._client({}) as mc:
                self.assertEqual(mc.agent, "agent-hermes")
                self.assertEqual(mc.project, "proj-default")

    def test_mcp_rejects_a_caller_supplied_identity(self):
        self._add_agent("hermes")
        with patch.dict(os.environ, {"MEMCORE_DB_PATH": self.db}), \
                patch.object(mcp_server, "DEFAULT_AGENT", ""):
            with self.assertRaises(PermissionError):
                mcp_server._client({"agent": "agent-hermes"})


if __name__ == "__main__":
    unittest.main()
