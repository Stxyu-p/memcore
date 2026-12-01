"""MCP tool surface: dormant domains stay out of the advertised list.

2026-12-01 audit: knowledge_topic, memory_topic, memory_triple, tripwire and the
trading pack held 0 rows in every real store and had zero audit actions, yet all
12 tools were advertised to every MCP client. The surface now defaults to
`minimal`; MEMCORE_MCP_SURFACE=full restores the complete list.
"""
import os
import unittest
from unittest import mock

from memcore import mcp_server


class SurfaceGateTest(unittest.TestCase):
    def test_minimal_hides_dormant_domains(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MEMCORE_MCP_SURFACE", None)
            names = {t["name"] for t in mcp_server.visible_tools()}
            self.assertNotIn("memory_tripwire_arm", names)
            self.assertNotIn("memory_triple_query", names)
            self.assertNotIn("memory_tripwire_arm", names)
            self.assertNotIn("trading_thesis", names)
            # Live domains stay advertised.
            for live in ("memory_remember", "memory_search", "memory_doctor",
                         "memory_graduation_candidates"):
                self.assertIn(live, names)
            self.assertEqual(
                len(mcp_server.visible_tools()),
                len(mcp_server.TOOLS) - len(mcp_server._DORMANT_TOOLS))

    def test_full_surface_restores_every_tool(self):
        with mock.patch.dict(os.environ, {"MEMCORE_MCP_SURFACE": "full"}):
            self.assertEqual(mcp_server.visible_tools(), mcp_server.TOOLS)

    def test_dormant_call_is_refused_with_a_hint(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MEMCORE_MCP_SURFACE", None)
            with self.assertRaises(mcp_server.MethodNotFound) as ctx:
                mcp_server.handle({
                    "method": "tools/call",
                    "params": {"name": "memory_tripwire_arm", "arguments": {}},
                })
            self.assertIn("MEMCORE_MCP_SURFACE=full", str(ctx.exception))

    def test_tools_list_uses_the_gated_surface(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MEMCORE_MCP_SURFACE", None)
            listed = mcp_server.handle({"method": "tools/list"})
            names = {t["name"] for t in listed["tools"]}
            self.assertNotIn("memory_tripwire_arm", names)


if __name__ == "__main__":
    unittest.main()
