import os
import tempfile
import unittest

from memcore import store
from memcore.application import MemoryApplication
from memcore.context import AgentContext


class TestMemoryApplication(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="memcore-application-test-")
        self.db_path = os.path.join(self.tmp_dir, "memory.db")
        conn = store.open_store(self.db_path)
        conn.execute("INSERT INTO project (id, name) VALUES (?, ?)", ("project-1", "Project One"))
        conn.execute("INSERT INTO agent (id, name, profile_key) VALUES (?, ?, ?)", ("agent-1", "Agent One", "agent-1"))
        conn.execute(
            "INSERT INTO project_membership (project_id, agent_id, role) VALUES (?, ?, 'owner')",
            ("project-1", "agent-1"),
        )
        conn.commit()
        conn.close()
        self.context = AgentContext(agent_id="agent-1", project_id="project-1")
        self.app = MemoryApplication(db_path=self.db_path)

    def test_remember_and_recall_use_the_supplied_context(self):
        memory_id = self.app.remember(self.context, "HARK uses MemCore for durable memory.")
        results = self.app.recall(self.context, "durable memory", limit=5)

        self.assertTrue(memory_id)
        self.assertEqual([item["id"] for item in results], [memory_id])

    def test_get_returns_only_memories_visible_in_context(self):
        memory_id = self.app.remember(self.context, "A private agent preference.", scope="private")

        result = self.app.get(self.context, memory_id)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["id"], memory_id)

    def test_unknown_store_binding_fails_closed_without_resolver(self):
        context = AgentContext(agent_id="agent-1", project_id="project-1", store_id="other")

        with self.assertRaises(ValueError):
            self.app.recall(context, "anything")

    def test_store_resolver_selects_configured_database(self):
        other_db = os.path.join(self.tmp_dir, "other.db")
        conn = store.open_store(other_db)
        conn.execute("INSERT INTO project (id, name) VALUES (?, ?)", ("project-1", "Project One"))
        conn.execute("INSERT INTO agent (id, name, profile_key) VALUES (?, ?, ?)", ("agent-1", "Agent One", "agent-1"))
        conn.execute(
            "INSERT INTO project_membership (project_id, agent_id, role) VALUES (?, ?, 'owner')",
            ("project-1", "agent-1"),
        )
        conn.commit()
        conn.close()

        app = MemoryApplication(
            db_path=self.db_path,
            store_resolver={"other": other_db},
        )
        context = AgentContext(agent_id="agent-1", project_id="project-1", store_id="other")
        memory_id = app.remember(context, "Stored in the alternate configured store.")

        self.assertTrue(memory_id)
        self.assertEqual(app.recall(context, "alternate configured"), [{
            "id": memory_id,
            "scope": "project",
            "lifecycle": "accepted",
            "verification": "unverified",
            "freshness": "fresh",
            "content": "Stored in the alternate configured store.",
            "content_truncated": False,
            "content_chars": len("Stored in the alternate configured store."),
            "owner": "agent-1",
            "rank": 1.0,
        }])


if __name__ == "__main__":
    unittest.main()
