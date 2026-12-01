"""Harness tests for MemCore skill graduation, standalone doctor --json, and hardening fixes."""
import telemetry_test_support  # noqa: F401 - must stay first
import contextlib
import hashlib
import io
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from memcore import (
    __main__ as cli,
    compaction,
    core,
    decision,
    export_project,
    graduation,
    mcp_server,
    sleep,
    store,
    topic,
    tripwire,
    vault,
)


class GraduationAndHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="memcore_grad_hard_")
        self.root = pathlib.Path(self.tmp.name)
        self.db_path = str(self.root / "memory.db")
        self.conn = store.open_store(self.db_path)
        self.pid = "proj-test"
        self.pid_other = "proj-other"
        self.aid1 = "agent-a"
        self.aid2 = "agent-b"
        with store.write_tx(self.conn):
            self.conn.execute("INSERT INTO project (id, name) VALUES (?, ?)", (self.pid, "default"))
            self.conn.execute("INSERT INTO project (id, name) VALUES (?, ?)", (self.pid_other, "other"))
            self.conn.execute("INSERT INTO agent (id, name, profile_key) VALUES (?, ?, ?)", (self.aid1, "alice", "alice"))
            self.conn.execute("INSERT INTO agent (id, name, profile_key) VALUES (?, ?, ?)", (self.aid2, "bob", "bob"))
            self.conn.execute("INSERT INTO project_membership (project_id, agent_id, role) VALUES (?, ?, 'owner')", (self.pid, self.aid1))
            self.conn.execute("INSERT INTO project_membership (project_id, agent_id, role) VALUES (?, ?, 'member')", (self.pid, self.aid2))
            self.conn.execute("INSERT INTO project_membership (project_id, agent_id, role) VALUES (?, ?, 'owner')", (self.pid_other, self.aid1))

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def test_graduation_lifecycle_draft_export_apply_dismiss(self):
        mid1, _ = core.create_memory(
            self.conn,
            self.pid,
            self.aid1,
            "SQLite WAL hardening:\n1. Always run `PRAGMA integrity_check` before backup.\n2. Never bump MIGRATIONS live.",
            scope="project",
            memory_type="lesson",
            lifecycle="accepted",
            when_to_use="When operating MemCore SQLite stores on Windows",
            topics=["sqlite"],
        )
        mid2, _ = core.create_memory(
            self.conn,
            self.pid,
            self.aid1,
            "ThinkPad L570: 16GB RAM i5-7200U hardware baseline",
            scope="project",
            memory_type="fact",
            lifecycle="accepted",
        )
        with store.write_tx(self.conn):
            self.conn.execute("UPDATE memory SET recall_count = 7 WHERE id IN (?, ?)", (mid1, mid2))

        cands = graduation.list_graduation_candidates(self.conn, project_id=self.pid, include_content=True)
        ids = {c["id"] for c in cands}
        self.assertEqual(ids, {mid1, mid2})

        draft = graduation.draft_graduation_candidate(self.conn, mid1, project_id=self.pid)
        self.assertEqual(draft["schema"], "skill-proof.candidate.v1")
        self.assertEqual(draft["source_tool"], "memcore")
        self.assertEqual(draft["category"], "sqlite")
        self.assertEqual(draft["verification_cmd"], "PRAGMA integrity_check")
        self.assertTrue(any("Never bump MIGRATIONS" in p for p in draft["pitfalls"]))
        self.assertIn(mid1, draft["evidence_refs"])

        jsonl = graduation.export_candidates_jsonl(self.conn, project_id=self.pid, memory_ids=[mid1])
        parsed = [json.loads(line) for line in jsonl.splitlines() if line.strip()]
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["slug"], draft["slug"])

        graduation.record_graduation(self.conn, self.pid, self.aid1, mid1, skill_slug=draft["slug"])
        graduation.dismiss_graduation(self.conn, self.pid, self.aid1, mid2, reason="static hardware inventory")

        remaining = core.skill_graduation_candidates(self.conn, project_id=self.pid)
        self.assertEqual(remaining, [])
        handled = graduation.list_graduation_candidates(self.conn, project_id=self.pid, include_handled=True)
        self.assertEqual(len(handled), 2)

    def test_standalone_doctor_json_hermes_absent_is_info(self):
        store.backup_store(self.db_path)
        absent_hermes = self.root / "no-hermes"
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(absent_hermes)}, clear=False):
            os.environ.pop("MEMCORE_HERMES_PLUGIN_DIR", None)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cli.main(["--db", self.db_path, "doctor", "--json"])
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["tool"], "memcore")
            self.assertEqual(payload["status"], "ok")
            hermes_chk = next(c for c in payload["checks"] if c["id"] == "hermes_integration" or c["id"] == "hermes_plugin")
            self.assertEqual(hermes_chk["status"], "info")

            # Explicit missing plugin dir must still fail
            os.environ["MEMCORE_HERMES_PLUGIN_DIR"] = str(self.root / "missing-plugin")
            buf2 = io.StringIO()
            with self.assertRaises(SystemExit) as cm:
                with contextlib.redirect_stdout(buf2):
                    cli.main(["--db", self.db_path, "doctor", "--json"])
            self.assertEqual(cm.exception.code, 1)

    def test_get_memories_include_evidence_and_calendar_year_numeric_demotion(self):
        mid, vid = core.create_memory(
            self.conn, self.pid, self.aid1,
            "9router gateway runs on port 20128",
            scope="project", memory_type="fact", lifecycle="accepted",
        )
        with store.write_tx(self.conn):
            self.conn.execute(
                "INSERT INTO evidence (id, kind, source_uri, source_label, authority) VALUES (?, 'file', ?, ?, 'source_backed')",
                ("ev-1", "memcore/config.yaml", "Gateway config"),
            )
            self.conn.execute(
                "INSERT INTO evidence_link (evidence_id, memory_version_id, relation) VALUES ('ev-1', ?, 'supports')",
                (vid,),
            )
        rows = core.get_memories(self.conn, self.pid, self.aid1, [mid], include_evidence=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["evidence"][0]["source_uri"], "memcore/config.yaml")
        self.assertEqual(rows[0]["evidence"][0]["relation"], "supports")

        row_tuple = (mid, "project", "accepted", "unverified", "current", "service runs on port 20128")
        # Calendar year 2026 in query must NOT falsely demote port 20128 when query asks about year + service
        kept = core._demote_numeric_mismatch("service status in 2026", [row_tuple])
        self.assertEqual(len(kept), 1)
        # Disjoint non-year port 8080 MUST still demote port 20128
        demoted = core._demote_numeric_mismatch("service port 8080", [row_tuple])
        self.assertEqual(demoted, [])

    def test_decision_privacy_and_fts_punctuation_safety(self):
        d_priv = decision.create_decision(
            self.conn, self.pid, self.aid1,
            "Private confidential-secret: (v1)", "Private rationale for alice",
            scope="private",
        )
        d_pub = decision.create_decision(
            self.conn, self.pid, self.aid1,
            "Shared architecture-decision: phase-3", "Public rationale",
            scope="project",
        )
        self.assertIsNone(decision.get_decision(self.conn, d_priv, self.aid2))
        self.assertIsNotNone(decision.get_decision(self.conn, d_priv, self.aid1))
        bob_hits = decision.recall_decisions(self.conn, self.pid, self.aid2, query="confidential-secret: (v1)*")
        self.assertEqual(bob_hits, [])
        pub_hits = decision.recall_decisions(self.conn, self.pid, self.aid2, query="architecture-decision: phase-3")
        self.assertEqual(len(pub_hits), 1)
        self.assertEqual(pub_hits[0]["id"], d_pub)
        with self.assertRaises(core.PermissionDenied):
            decision.supersede_decision(self.conn, d_priv, self.aid2, "Hijack", "No")

    def test_sleep_skips_pinned_and_other_private_and_closes_valid_until(self):
        m_pin, _ = core.create_memory(self.conn, self.pid, self.aid1, "TopicAlpha: first rule pinned", scope="project", lifecycle="accepted")
        with store.write_tx(self.conn):
            self.conn.execute("UPDATE memory SET pinned = 1 WHERE id = ?", (m_pin,))
        m_b1, _ = core.create_memory(self.conn, self.pid, self.aid2, "TopicAlpha: bob private item one", scope="private", lifecycle="accepted")
        m_b2, _ = core.create_memory(self.conn, self.pid, self.aid2, "TopicAlpha: bob private item two", scope="private", lifecycle="accepted")
        m_p1, v_p1 = core.create_memory(self.conn, self.pid, self.aid1, "TopicBeta: item one details", scope="project", lifecycle="accepted")
        m_p2, v_p2 = core.create_memory(self.conn, self.pid, self.aid1, "TopicBeta: item two details", scope="project", lifecycle="accepted")

        stats = sleep.consolidate_memories(self.conn, self.aid1, self.pid, vault_dir=self.root / "vault")
        self.assertEqual(stats["clusters_consolidated"], 1)
        self.assertEqual(self.conn.execute("SELECT lifecycle FROM memory WHERE id=?", (m_pin,)).fetchone()[0], "accepted")
        self.assertEqual(self.conn.execute("SELECT lifecycle FROM memory WHERE id=?", (m_b1,)).fetchone()[0], "accepted")
        self.assertEqual(self.conn.execute("SELECT lifecycle FROM memory WHERE id=?", (m_b2,)).fetchone()[0], "accepted")
        self.assertEqual(self.conn.execute("SELECT lifecycle FROM memory WHERE id=?", (m_p1,)).fetchone()[0], "superseded")
        vu1 = self.conn.execute("SELECT valid_until FROM memory_version WHERE id=?", (v_p1,)).fetchone()[0]
        vu2 = self.conn.execute("SELECT valid_until FROM memory_version WHERE id=?", (v_p2,)).fetchone()[0]
        self.assertIsNotNone(vu1)
        self.assertIsNotNone(vu2)

    def test_export_seal_vault_scope_compaction_and_topic_rowcount(self):
        # 1. Missing seal must fail import
        bad_snap = self.root / "unsealed.jsonl"
        bad_snap.write_text(json.dumps({"type": "header", "version": 1}) + "\n", encoding="utf-8")
        with self.assertRaises(core.MemCoreError):
            export_project.import_project_snapshot(self.conn, self.pid, self.aid1, bad_snap)

        # 2. Valid snapshot containing tombstone imports with tomb- ID
        row = {"type": "tombstone", "fingerprint": "0123456789abcdef", "scope": "old-proj", "reason": "bad"}
        line = json.dumps(row)
        seal = hashlib.sha256(line.encode("utf-8")).hexdigest()
        good_snap = self.root / "sealed.jsonl"
        good_snap.write_text(json.dumps({"type": "header", "version": 1, "seal_sha256": seal}) + "\n" + line + "\n", encoding="utf-8")
        res = export_project.import_project_snapshot(self.conn, self.pid, self.aid1, good_snap)
        self.assertEqual(res["imported_tombstones"], 1)
        tid = self.conn.execute("SELECT id, scope FROM tombstone WHERE claim_fingerprint='0123456789abcdef'").fetchone()
        self.assertTrue(tid[0].startswith("tomb-"))
        self.assertEqual(tid[1], self.pid)

        # 3. Project-scoped vault export must not leak private rows from other projects
        core.create_memory(self.conn, self.pid_other, self.aid1, "Secret other project private note", scope="private", lifecycle="accepted")
        vdir = self.root / "vault_out"
        vstats = vault.export_vault(self.conn, vdir, project_id=self.pid)
        self.assertEqual(vstats["profile_memories"], 0)

        # 4. Compaction uses ISO UTC timestamps ending in Z
        m_old, v_old = core.create_memory(self.conn, self.pid, self.aid1, "Historical fact for compaction", scope="project", lifecycle="accepted")
        with store.write_tx(self.conn):
            self.conn.execute("UPDATE memory SET created_at = '2020-01-01T00:00:00Z' WHERE id = ?", (m_old,))
        comp = compaction.compact_project_memories(self.conn, self.pid, self.aid1, older_than_days=14, dry_run=False)
        self.assertEqual(comp["compacted_count"], 1)
        vu = self.conn.execute("SELECT valid_until FROM memory_version WHERE id=?", (v_old,)).fetchone()[0]
        self.assertTrue(vu.endswith("Z") and "T" in vu)

        # 5. Topic delete returns exact rowcount (not cumulative total_changes)
        topic.create_topic(self.conn, "temp-topic")
        dres = topic.delete_topic(self.conn, "temp-topic")
        self.assertEqual(dres["deleted"], 1)
        self.assertEqual(dres["memories_unlinked"], 0)

    def test_mcp_new_tools_readonly_client_and_tripwire_project_id(self):
        mid, _ = core.create_memory(
            self.conn, self.pid, self.aid1,
            "Deploy step:\n1. Run `memcore doctor --json` cleanly.",
            scope="project", memory_type="lesson", lifecycle="accepted",
        )
        with store.write_tx(self.conn):
            self.conn.execute("UPDATE memory SET recall_count = 6 WHERE id = ?", (mid,))
        store.backup_store(self.db_path)

        with mock.patch.dict(
            os.environ,
            {
                "MEMCORE_DB_PATH": self.db_path,
                "MEMCORE_PROJECT": "default",
                "MEMCORE_AGENT": "alice",
                "HERMES_HOME": str(self.root / "no-hermes"),
                # Tripwire tools ship dormant in the minimal surface; this test
                # exercises them, so it asks for the full list explicitly.
                "MEMCORE_MCP_SURFACE": "full",
            },
            clear=False,
        ):
            os.environ.pop("MEMCORE_HERMES_PLUGIN_DIR", None)
            # Arm tripwire via MCP and verify memory_tripwire_check resolves name 'default' -> 'proj-test'
            arm_res = mcp_server.handle({
                "method": "tools/call",
                "params": {
                    "name": "memory_tripwire_arm",
                    "arguments": {
                        "error_pattern": "Database is locked",
                        "failed_action": "Skip BEGIN IMMEDIATE",
                        "project": "default",
                    },
                },
            })
            self.assertFalse(arm_res["isError"])
            chk_res = mcp_server.handle({
                "method": "tools/call",
                "params": {
                    "name": "memory_tripwire_check",
                    "arguments": {"query": "locked", "project": "default"},
                },
            })
            chk_data = json.loads(chk_res["content"][0]["text"])
            self.assertEqual(chk_data["count"], 1)
            self.assertEqual(chk_data["project"], self.pid)

            # memory_doctor via MCP (read-only client path)
            doc_res = mcp_server.handle({
                "method": "tools/call",
                "params": {"name": "memory_doctor", "arguments": {"skip_binding_check": True, "project": "default"}},
            })
            doc_data = json.loads(doc_res["content"][0]["text"])
            self.assertEqual(doc_data["tool"], "memcore")
            self.assertEqual(doc_data["status"], "ok")

            # memory_graduation_candidates & memory_graduate draft/dismiss
            gc_res = mcp_server.handle({
                "method": "tools/call",
                "params": {"name": "memory_graduation_candidates", "arguments": {"project": "default"}},
            })
            gc_data = json.loads(gc_res["content"][0]["text"])
            self.assertEqual(gc_data["count"], 1)
            draft_res = mcp_server.handle({
                "method": "tools/call",
                "params": {"name": "memory_graduate", "arguments": {"action": "draft", "memory_id": mid, "project": "default"}},
            })
            draft_data = json.loads(draft_res["content"][0]["text"])
            self.assertEqual(draft_data["candidate"]["schema"], "skill-proof.candidate.v1")

    def test_cli_support_no_circular_import(self):
        repo_root = str(pathlib.Path(__file__).resolve().parents[1])
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from memcore.cli_support import _sync_memcore_global_skill, _sync_memcore_antigravity_schema; print('ok')",
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("ok", proc.stdout)

    def test_inspect_storage_health_immutable_wal_vs_genuine_delete(self):
        # Checkpoint/close WAL DB then inspect under ?mode=ro&immutable=1
        self.conn.close()
        wal_uri = pathlib.Path(self.db_path).resolve().as_uri() + "?mode=ro&immutable=1"
        imm_conn = sqlite3.connect(wal_uri, uri=True)
        try:
            health = store.inspect_storage_health(imm_conn, self.db_path)
            self.assertEqual(health["journal_mode"], "wal")
        finally:
            imm_conn.close()
            self.conn = store.open_store(self.db_path)

        # Genuine journal_mode=DELETE DB must still report 'delete'
        del_path = self.root / "delete_mode.db"
        del_conn = store.open_store(str(del_path))
        try:
            del_conn.execute("PRAGMA journal_mode=DELETE")
            del_conn.commit() if getattr(del_conn, "in_transaction", False) else None
        finally:
            del_conn.close()
        del_ro = sqlite3.connect(del_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            del_health = store.inspect_storage_health(del_ro, str(del_path))
            self.assertEqual(del_health["journal_mode"], "delete")
        finally:
            del_ro.close()


if __name__ == "__main__":
    unittest.main()
