import unittest

from memcore.context import AgentContext


class TestAgentContext(unittest.TestCase):
    def test_context_is_immutable_and_keeps_resolved_identity(self):
        context = AgentContext(
            agent_id="agent-1",
            project_id="project-1",
            store_id="primary",
            profile_id="profile-1",
            workspace="/workspace/app",
            session_id="session-1",
        )

        self.assertEqual(context.agent_id, "agent-1")
        self.assertEqual(context.project_id, "project-1")
        self.assertEqual(context.store_id, "primary")
        self.assertEqual(context.profile_id, "profile-1")
        self.assertEqual(context.workspace, "/workspace/app")
        self.assertEqual(context.session_id, "session-1")
        with self.assertRaises((AttributeError, TypeError)):
            context.agent_id = "agent-2"

    def test_store_binding_defaults_to_default(self):
        context = AgentContext(agent_id="agent-1", project_id="project-1")

        self.assertEqual(context.store_id, "default")

    def test_rejects_blank_required_identity_fields(self):
        for field in ("agent_id", "project_id", "store_id"):
            with self.subTest(field=field):
                values = {"agent_id": "agent-1", "project_id": "project-1"}
                values[field] = "   "
                with self.assertRaises(ValueError):
                    AgentContext(**values)

    def test_rejects_non_string_required_identity_fields(self):
        with self.assertRaises(TypeError):
            AgentContext(agent_id=None, project_id="project-1")
        with self.assertRaises(TypeError):
            AgentContext(agent_id="agent-1", project_id=42)

    def test_normalizes_optional_blank_metadata_to_none(self):
        context = AgentContext(
            agent_id=" agent-1 ",
            project_id=" project-1 ",
            profile_id=" ",
            workspace="",
            session_id=None,
        )

        self.assertEqual(context.agent_id, "agent-1")
        self.assertEqual(context.project_id, "project-1")
        self.assertIsNone(context.profile_id)
        self.assertIsNone(context.workspace)
        self.assertIsNone(context.session_id)


if __name__ == "__main__":
    unittest.main()
