import os
import tempfile
import unittest

from memcore import store
from memcore.application import MemoryApplication
from memcore.context import AgentContext


class TestMemoryApplication(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="memcore-application-test-")
        self.addCleanup(self.tmp_dir.cleanup)
        self.db_path = os.path.join(self.tmp_dir.name, "memory.db")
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

    def test_promote_moves_private_memory_to_project_scope(self):
        memory_id = self.app.remember(
            self.context, "Promote this private preference.", scope="private"
        )

        self.app.promote(self.context, memory_id)
        result = self.app.get(self.context, memory_id)

        self.assertEqual(result[0]["scope"], "project")

    def test_supersede_updates_the_current_memory_content(self):
        memory_id = self.app.remember(self.context, "The active cache is Redis.")

        self.app.supersede(
            self.context, memory_id, "The active cache is Dragonfly.",
            reason="The deployment changed.",
        )
        results = self.app.recall(self.context, "active cache", limit=5)

        self.assertEqual([item["id"] for item in results], [memory_id])
        self.assertIn("Dragonfly", results[0]["content"])

    def test_reject_removes_memory_from_governed_recall(self):
        memory_id = self.app.remember(self.context, "Retire this temporary preference.")

        self.app.reject(self.context, memory_id, reason="No longer valid.")

        self.assertEqual(
            self.app.recall(self.context, "temporary preference", limit=5), []
        )

    def test_feedback_returns_the_applied_stale_outcome(self):
        memory_id = self.app.remember(self.context, "A fact that became stale.")

        result = self.app.feedback(self.context, memory_id, "stale")

        self.assertEqual(result, {"memory_id": memory_id, "outcome": "stale"})

    def test_callable_store_resolver_selects_configured_database(self):
        app = MemoryApplication(store_resolver=lambda store_id: self.db_path)
        context = AgentContext(
            agent_id="agent-1", project_id="project-1", store_id="callable"
        )

        memory_id = app.remember(context, "Resolved by a trusted callable.")
        results = app.recall(context, "trusted callable")

        self.assertEqual([item["id"] for item in results], [memory_id])

    def test_unknown_store_binding_fails_closed_without_resolver(self):
        context = AgentContext(agent_id="agent-1", project_id="project-1", store_id="other")

        with self.assertRaises(ValueError):
            self.app.recall(context, "anything")

    def test_store_resolver_selects_configured_database(self):
        other_db = os.path.join(self.tmp_dir.name, "other.db")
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
        results = app.recall(context, "alternate configured")
        self.assertEqual([item["id"] for item in results], [memory_id])
        self.assertIn("Stored in the alternate configured store.", results[0]["content"])


if __name__ == "__main__":
    unittest.main()
