"""Round-trip regression tests for memcore.mcp_server."""
import telemetry_test_support  # noqa: F401 - isolates MEMCORE_DATA_DIR

import json
import os
import pathlib
import shutil
import unittest

from memcore import mcp_server
from tmp_support import mkdtemp


class TestMcpServer(unittest.TestCase):
    def setUp(self):
        self.tmpdir = mkdtemp()
        self.db_path = str(pathlib.Path(self.tmpdir) / "mcp_test.db")
        self._prev_db = os.environ.get("MEMCORE_DB_PATH")
        self._prev_agent = os.environ.get("MEMCORE_AGENT")
        os.environ["MEMCORE_DB_PATH"] = self.db_path
        os.environ["MEMCORE_AGENT"] = "agent-mcp-test"

    def tearDown(self):
        if self._prev_db is None:
            os.environ.pop("MEMCORE_DB_PATH", None)
        else:
            os.environ["MEMCORE_DB_PATH"] = self._prev_db
        if self._prev_agent is None:
            os.environ.pop("MEMCORE_AGENT", None)
        else:
            os.environ["MEMCORE_AGENT"] = self._prev_agent
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _call_tool(self, name: str, arguments: dict) -> dict:
        resp = mcp_server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        self.assertFalse(resp["isError"], resp)
        return json.loads(resp["content"][0]["text"])

    def test_tools_list_surface_and_no_topics_schema(self):
        res = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = res["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(len(names), 18)
        self.assertNotIn("memory_triple_query", names)
        self.assertFalse(any(n.startswith("memory_tripwire_") for n in names))
        for tool in tools:
            props = tool["inputSchema"].get("properties", {})
            self.assertNotIn("topics", props, f"stale topics property in {tool['name']}")

    def test_remember_list_search_get_status_gotchas_roundtrip(self):
        body = (
            "# MCP Roundtrip Rule\n"
            "- Keep WAL pragmas intact in `memcore/store.py`.\n"
            "- Never leak stale topic references.\n"
        )
        rem = self._call_tool(
            "memory_remember",
            {
                "content": body,
                "memory_type": "lesson",
                "source_file": "memcore/store.py",
                "when_to_use": "when testing MCP server roundtrip",
            },
        )
        self.assertTrue(rem["success"])
        mid = rem["memory_id"]
        self.assertTrue(mid.startswith("mem-"))

        listed = self._call_tool("memory_list", {"limit": 10})
        self.assertTrue(listed["success"])
        self.assertTrue(any(item["id"] == mid for item in listed["results"]))

        searched = self._call_tool(
            "memory_search", {"query": "WAL pragmas store.py", "limit": 5}
        )
        self.assertTrue(searched["success"])
        self.assertTrue(any(item["id"] == mid for item in searched["results"]))

        got_full = self._call_tool("memory_get", {"memory_id": mid, "level": "full"})
        self.assertTrue(got_full["success"])
        self.assertEqual(got_full["count"], 1)
        self.assertIn("Keep WAL pragmas intact", got_full["results"][0]["content"])

        got_outline = self._call_tool(
            "memory_get", {"memory_id": mid, "level": "outline"}
        )
        self.assertTrue(got_outline["success"])
        self.assertEqual(got_outline["level"], "outline")
        self.assertNotIn("content", got_outline["results"][0])
        self.assertIn("outline", got_outline["results"][0])

        status = self._call_tool("memory_status", {})
        self.assertTrue(status["success"])
        self.assertEqual(status["accepted_memories"], 1)

        gotchas = self._call_tool("memory_gotchas", {"file_path": "memcore/store.py"})
        self.assertTrue(gotchas["success"])
        self.assertGreaterEqual(gotchas["total_count"], 1)
        self.assertTrue(any(m["id"] == mid for m in gotchas["memories"]))


if __name__ == "__main__":
    unittest.main()
