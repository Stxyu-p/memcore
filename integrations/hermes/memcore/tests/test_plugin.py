"""MemCore plugin unit tests: binding, recall budget, tool schemas, tools.

Stdlib unittest. The tools run against a real temp MemCore store —
including the cross-profile loop (A remembers, B recalls) that is the
point of Phase 2.
"""
import importlib.util
import hashlib
import json
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT))

import plugin  # noqa: E402


def make_config(store_path=None, project='demo', agent=None, bindings=None,
                auto_join=False, budget=1200, max_items=8):
    memcore = {'default_project': project}
    if store_path:
        memcore['store_path'] = store_path
    if agent:
        memcore['agent_name'] = agent
    if bindings is not None:
        memcore['path_bindings'] = bindings
    if auto_join:
        memcore['auto_join'] = True
    memcore['inject'] = {'budget_chars': budget, 'max_items': max_items}
    return {'plugins': {'memcore': memcore}}


class TestProjectResolution(unittest.TestCase):

    def test_exact_match(self):
        b = [{'path': 'C:/work/memcore', 'project': 'memcore'}]
        self.assertEqual(plugin.resolve_project('C:/work/memcore', b), 'memcore')

    def test_nested_path_matches_longest_prefix(self):
        b = [{'path': 'C:/work', 'project': 'general'},
             {'path': 'C:/work/memcore', 'project': 'memcore'}]
        self.assertEqual(plugin.resolve_project('C:/work/memcore/src', b), 'memcore')

    def test_no_match_uses_default(self):
        b = [{'path': 'C:/work', 'project': 'general'}]
        self.assertEqual(plugin.resolve_project('D:/elsewhere', b, 'fallback'), 'fallback')

    def test_no_bindings_no_default_is_fail_closed(self):
        self.assertIsNone(plugin.resolve_project('C:/anywhere', [], None))
        self.assertIsNone(plugin.resolve_project('C:/anywhere', None, None))

    def test_case_and_separator_insensitive(self):
        b = [{'path': 'C:\\Work\\MemCore', 'project': 'memcore'}]
        self.assertEqual(plugin.resolve_project('c:/work/memcore/sub', b), 'memcore')

    def test_prefix_must_be_path_boundary(self):
        b = [{'path': 'C:/work/mem', 'project': 'mem'}]
        # 'memcore' starts with 'mem' but not 'mem/' — must NOT match
        self.assertIsNone(plugin.resolve_project('C:/work/memcore', b, None))


class TestBindingFromConfig(unittest.TestCase):

    def test_profile_name_is_agent_default(self):
        agent, project = plugin.binding_from_config(
            make_config(project='demo'), profile_name='gamma')
        self.assertEqual(agent, 'gamma')
        self.assertEqual(project, 'demo')

    def test_require_binding_raises_without_project(self):
        with self.assertRaises(plugin.ConfigError):
            plugin.require_binding({'plugins': {'memcore': {'agent_name': 'gamma'}}})

    def test_require_binding_raises_without_any_config(self):
        with self.assertRaises(plugin.ConfigError):
            plugin.require_binding({}, profile_name='gamma')

    def test_require_binding_ok(self):
        agent, project = plugin.require_binding(
            make_config(project='demo'), profile_name='gamma')
        self.assertEqual((agent, project), ('gamma', 'demo'))

    def test_store_path_expands_user_home_consistently(self):
        cfg = make_config(store_path='~/.memcore/test-expand.db')
        path = pathlib.Path(plugin.default_store_path(cfg))
        self.assertNotIn('~', str(path))
        self.assertTrue(str(path).startswith(str(pathlib.Path.home())))

    def test_binding_uses_session_scoped_runtime_cwd(self):
        from agent.runtime_cwd import set_session_cwd, clear_session_cwd
        with tempfile.TemporaryDirectory() as root:
            one = pathlib.Path(root) / 'one'
            two = pathlib.Path(root) / 'two'
            one.mkdir()
            two.mkdir()
            cfg = make_config(project=None, bindings=[
                {'path': str(one), 'project': 'one'},
                {'path': str(two), 'project': 'two'},
            ])
            try:
                set_session_cwd(str(one))
                self.assertEqual(plugin.binding_from_config(cfg, 'gamma')[1], 'one')
                set_session_cwd(str(two))
                self.assertEqual(plugin.binding_from_config(cfg, 'gamma')[1], 'two')
            finally:
                clear_session_cwd()


class TestProjectIdResolution(unittest.TestCase):

    def test_project_config_accepts_exact_project_id(self):
        with tempfile.TemporaryDirectory(prefix='memcore_project_id_') as root:
            db = str(pathlib.Path(root) / 'memory.db')
            conn = plugin.store.open_store(db)
            try:
                conn.execute("INSERT INTO project (id,name) VALUES ('uuid-project-123','demo')")
                self.assertEqual(
                    plugin._resolve_project_id(conn, 'uuid-project-123'),
                    'uuid-project-123'
                )
                self.assertEqual(plugin._resolve_project_id(conn, 'demo'), 'uuid-project-123')
            finally:
                conn.close()

    def test_ambiguous_project_name_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix='memcore_project_ambiguous_') as root:
            db = str(pathlib.Path(root) / 'memory.db')
            conn = plugin.store.open_store(db)
            try:
                conn.execute('DROP INDEX IF EXISTS idx_project_name_unique')
                conn.execute("INSERT INTO project (id,name) VALUES ('project-a','same-slug')")
                conn.execute("INSERT INTO project (id,name) VALUES ('project-b','same-slug')")
                with self.assertRaises(plugin.ConfigError):
                    plugin._resolve_project_id(conn, 'same-slug')
            finally:
                conn.close()


class TestRegistrationBridge(unittest.TestCase):

    def test_entrypoint_registers_only_native_memory_provider(self):
        init_path = PLUGIN_ROOT / '__init__.py'
        spec = importlib.util.spec_from_file_location(
            'memcore_registration_test', init_path,
            submodule_search_locations=[str(PLUGIN_ROOT)]
        )
        registration = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = registration
        try:
            spec.loader.exec_module(registration)

            class FakeCtx:
                def __init__(self):
                    self.provider = None
                    self.hooks = []
                    self.tools = []
                    self.llm = type(
                        'FakeLlm', (), {'complete_structured': lambda self, **kwargs: None}
                    )()
                def register_memory_provider(self, provider):
                    self.provider = provider
                def register_hook(self, *args, **kwargs):
                    self.hooks.append((args, kwargs))
                def register_tool(self, *args, **kwargs):
                    self.tools.append((args, kwargs))

            ctx = FakeCtx()
            registration.register(ctx)
            self.assertIsNotNone(ctx.provider)
            self.assertEqual(ctx.provider.name, 'memcore')
            self.assertIs(ctx.provider._plugin_llm, ctx.llm)
            self.assertEqual(ctx.hooks, [])
            self.assertEqual(ctx.tools, [])
            self.assertIn('memory_review_queue',
                          {s['name'] for s in ctx.provider.get_tool_schemas()})
        finally:
            sys.modules.pop(spec.name, None)


class TestCompactIndexBlock(unittest.TestCase):
    @staticmethod
    def row(i, content, scope='project', lifecycle='accepted', verification='source_backed', freshness='current'):
        return (f'mem-{i}', scope, lifecycle, verification, freshness, content)

    def test_compact_index_empty(self):
        self.assertEqual(plugin.build_compact_index_block([], []), '')

    def test_compact_index_includes_id_and_badge(self):
        rows = [self.row(1, 'Fact one', scope='project'), self.row(2, 'Fact two', scope='private')]
        block = plugin.build_compact_index_block([], rows)
        self.assertIn('- #mem-1 [project|accepted] Fact one', block)
        self.assertIn('- #mem-2 [private|accepted] Fact two', block)
        self.assertIn('(Details: call memory_show(id) or memory_search(query))', block)

    def test_compact_index_truncates_long_content(self):
        rows = [self.row(1, 'x' * 200)]
        block = plugin.build_compact_index_block([], rows)
        self.assertIn('- #mem-1 [project|accepted]', block)
        self.assertIn('…', block)
        # Content part should be bounded (~80 chars)
        line = [l for l in block.splitlines() if l.startswith('- #mem-1')][0]
        self.assertLessEqual(len(line), 120)


class TestRecallBlock(unittest.TestCase):

    def test_oversized_fact_is_skipped_without_losing_short_following_fact(self):
        rows = [self.row(1, 'x' * 400), self.row(2, 'Use SQLite only for local tests.')]
        block = plugin.build_recall_block([], rows, budget_chars=180)
        self.assertNotIn('xxx', block)
        self.assertIn('Use SQLite only for local tests.', block)
        self.assertEqual(block.count('- ['), 1)

    @staticmethod
    def row(i, content, scope='project'):
        return (f'mem-{i}', scope, 'accepted', 'source_backed', 'current', content)

    def test_empty_rows_give_empty_block(self):
        self.assertEqual(plugin.build_recall_block([], []), '')

    def test_pinned_first_then_hits_deduped(self):
        pinned = [self.row(1, 'pinned rule')]
        hits = [self.row(1, 'pinned rule'), self.row(2, 'searched fact')]
        block = plugin.build_recall_block(pinned, hits)
        self.assertIn('pinned rule', block)
        self.assertIn('searched fact', block)
        self.assertEqual(block.count('pinned rule'), 1)

    def test_budget_respected(self):
        rows = [self.row(i, 'x' * 200) for i in range(20)]
        block = plugin.build_recall_block([], rows, budget_chars=300, max_items=20)
        self.assertLessEqual(len(block), 300)

    def test_budget_includes_header_and_ellipsis(self):
        rows = [self.row(1, 'x' * 120), self.row(2, 'y' * 120)]
        block = plugin.build_recall_block([], rows, budget_chars=280, max_items=8)
        self.assertLessEqual(len(block), 280)

    def test_max_items_respected(self):
        rows = [self.row(i, f'fact {i}') for i in range(10)]
        block = plugin.build_recall_block([], rows, budget_chars=100000, max_items=3)
        self.assertEqual(block.count('- ['), 3)

    def test_whitespace_collapsed(self):
        block = plugin.build_recall_block([], [self.row(1, 'line1\n  line2\t tab')])
        self.assertIn('line1 line2 tab', block)

    def test_pinned_cannot_starve_query_hits(self):
        """A: pinned rows must not eat the whole budget when hits exist.

        Before the share cap, 5 long Golden pins filled a 1200-char block and
        zero search hits rendered, so query ranking had no effect on what the
        model actually read.
        """
        pinned = [self.row(i, 'pinned rule %d ' % i + 'w' * 200) for i in range(5)]
        hits = [self.row(100 + i, 'query match %d ' % i + 'w' * 200)
                for i in range(5)]
        block = plugin.build_recall_block(pinned, hits, budget_chars=1200, max_items=8)
        lines = [l for l in block.splitlines() if l.startswith('- [')]
        from_pinned = [l for l in lines if 'pinned rule' in l]
        from_hits = [l for l in lines if 'query match' in l]
        self.assertTrue(from_hits, 'search hits got no render space at all')
        self.assertLess(len(from_pinned), len(pinned))
        self.assertLessEqual(len(block), 1200)

    def test_pinned_cap_off_when_no_hits(self):
        """No hits -> nothing to reserve for; pinned may use the full budget."""
        pinned = [self.row(i, 'pinned rule %d ' % i + 'w' * 200) for i in range(5)]
        capped = plugin.build_recall_block(pinned, [], budget_chars=1200, max_items=8)
        uncapped = plugin.build_recall_block(pinned, [], budget_chars=1200,
                                             max_items=8, pinned_max_share=0.1)
        self.assertEqual(capped.count('- ['), uncapped.count('- ['))

    def test_pinned_max_share_is_clamped(self):
        """Hostile config values must not crash or invert the cap."""
        pinned = [self.row(1, 'pinned rule ' + 'w' * 200)]
        hits = [self.row(2, 'query match ' + 'w' * 200)]
        for share in (0, 1, -5, 99, None, 'bad'):
            block = plugin.build_recall_block(pinned, hits, budget_chars=1200,
                                              max_items=8, pinned_max_share=share)
            self.assertLessEqual(len(block), 1200, share)

    def test_recall_block_exposes_trust_state(self):
        row = ('mem-candidate', 'project', 'candidate', 'unverified', 'current', 'pending claim')
        block = plugin.build_recall_block([], [row])
        self.assertIn('[project | candidate | unverified | current] pending claim', block)


class TestToolSchemas(unittest.TestCase):

    def test_eight_tools_registered(self):
        names = [t['name'] for t in plugin.TOOL_SCHEMAS]
        self.assertEqual(names, [
            'memory_remember', 'memory_search', 'memory_list', 'memory_show',
            'memory_promote', 'memory_supersede', 'memory_reject',
            'memory_feedback'])

    def test_no_identity_or_scope_params_in_schemas(self):
        forbidden = {'agent', 'agent_id', 'agent_name', 'project',
                     'project_id', 'scope', 'scope_hint'}
        for t in plugin.TOOL_SCHEMAS:
            props = set(t['parameters'].get('properties', {}))
            self.assertFalse(forbidden & props,
                             f'{t["name"]} leaks identity params: {forbidden & props}')

    def test_every_tool_has_a_handler(self):
        for t in plugin.TOOL_SCHEMAS:
            self.assertTrue(callable(t['handler']))


class ToolTestBase(unittest.TestCase):
    """Real temp store shared by the tool-integration tests."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='memcore_plugin_')
        self.store = str(pathlib.Path(self.tmp.name) / 'memory.db')
        self.config = make_config(store_path=self.store, project='demo')
        plugin.reset_conn()
        # bootstrap: agent + project + memberships via auto_join
        plugin.auto_join({'config': make_config(
            store_path=self.store, project='demo', agent='gamma', auto_join=True),
            'profile_name': 'gamma'})
        plugin.auto_join({'config': make_config(
            store_path=self.store, project='demo', agent='alpha', auto_join=True),
            'profile_name': 'alpha'})

    def tearDown(self):
        plugin.reset_conn()
        self.tmp.cleanup()

    def ctx(self, agent):
        return {'config': make_config(store_path=self.store, project='demo'),
                'profile_name': agent}


class TestToolsAgainstRealStore(ToolTestBase):

    def test_remember_then_cross_profile_recall(self):
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'Deploy uses go build -ldflags -s -w'},
            self.ctx('gamma')))
        self.assertTrue(out['success'])
        seen = json.loads(plugin.tool_memory_search(
            {'query': 'deploy go build'}, self.ctx('alpha')))
        self.assertTrue(seen['success'])
        self.assertEqual(len(seen['results']), 1)
        self.assertIn('go build', seen['results'][0]['content'])
        self.assertEqual(seen['results'][0]['freshness'], 'current')

    def test_memory_list_browses_bound_project(self):
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'Listable project fact'}, self.ctx('gamma')))
        self.assertTrue(out['success'], out)
        listed = json.loads(plugin.tool_memory_list(
            {'limit': 10}, self.ctx('gamma')))
        self.assertTrue(listed['success'], listed)
        ids = [r['id'] for r in listed['results']]
        self.assertIn(out['memory_id'], ids)
        row = [r for r in listed['results'] if r['id'] == out['memory_id']][0]
        self.assertEqual(row['lifecycle'], 'accepted')
        self.assertEqual(row['type'], 'note')

    def test_memory_show_returns_provenance_and_versions(self):
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'Showable fact', 'source_commit': 'abc123'},
            self.ctx('gamma')))
        self.assertTrue(out['success'], out)
        shown = json.loads(plugin.tool_memory_show(
            {'memory_id': out['memory_id']}, self.ctx('gamma')))
        self.assertTrue(shown['success'], shown)
        self.assertEqual(shown['memory']['id'], out['memory_id'])
        self.assertEqual(shown['version']['content'], 'Showable fact')
        self.assertEqual(shown['version']['source_commit'], 'abc123')
        self.assertEqual(len(shown['versions']), 1)

    def test_memory_show_blocks_other_agents_private_memory(self):
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'private-ish fact'}, self.ctx('gamma')))
        self.assertTrue(out['success'], out)
        conn = plugin._get_conn(self.store)
        conn.execute(
            "UPDATE memory SET scope='private' WHERE id=?", (out['memory_id'],)
        )
        conn.commit()
        shown = json.loads(plugin.tool_memory_show(
            {'memory_id': out['memory_id']}, self.ctx('alpha')))
        self.assertFalse(shown['success'])
        self.assertIn('not accessible', shown['error'])

    def test_remember_and_supersede_store_source_provenance(self):
        source = pathlib.Path(self.tmp.name) / 'config.py'
        source.write_text('PORT = 4310\n', encoding='utf-8')
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'Service port is 4310', 'source_file': str(source),
             'source_commit': 'source-commit-one'}, self.ctx('gamma')))
        self.assertTrue(out['success'], out)
        conn = plugin._get_conn(self.store)
        original = conn.execute(
            'SELECT source_hash, source_commit, source_file FROM memory_version '
            'WHERE id=?', (out['version_id'],)
        ).fetchone()
        self.assertEqual(original, (
            hashlib.sha256(source.read_bytes()).hexdigest(),
            'source-commit-one', str(source.resolve())
        ))

        source.write_text('PORT = 4311\n', encoding='utf-8')
        superseded = json.loads(plugin.tool_memory_supersede(
            {'memory_id': out['memory_id'], 'new_content': 'Service port is 4311',
             'source_file': str(source), 'source_commit': 'source-commit-two'},
            self.ctx('gamma')))
        self.assertTrue(superseded['success'], superseded)
        current = conn.execute(
            'SELECT v.source_hash, v.source_commit, v.source_file '
            'FROM memory m JOIN memory_version v ON v.id=m.current_version_id '
            'WHERE m.id=?', (out['memory_id'],)
        ).fetchone()
        self.assertEqual(current, (
            hashlib.sha256(source.read_bytes()).hexdigest(),
            'source-commit-two', str(source.resolve())
        ))

    def test_remember_scope_cannot_be_model_overridden(self):
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'shared deployment preference', 'scope_hint': 'private'},
            self.ctx('gamma')))
        self.assertTrue(out['success'])
        self.assertEqual(out['scope'], 'project')
        seen = json.loads(plugin.tool_memory_search(
            {'query': 'shared deployment preference'}, self.ctx('alpha')))
        self.assertEqual(len(seen['results']), 1)
        self.assertEqual(seen['results'][0]['scope'], 'project')

    def test_tool_calls_work_across_threads(self):
        created = json.loads(plugin.tool_memory_remember(
            {'content': 'thread local sqlite connection proof'}, self.ctx('gamma')))
        self.assertTrue(created['success'])
        results = []
        thread = threading.Thread(target=lambda: results.append(json.loads(
            plugin.tool_memory_search({'query': 'thread local sqlite'}, self.ctx('gamma'))
        )))
        thread.start()
        thread.join()
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]['success'], results[0])
        self.assertEqual(len(results[0]['results']), 1)

    def test_feedback_rolls_back_if_audit_insert_fails(self):
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'atomic feedback candidate'}, self.ctx('gamma')))
        mem_id = out['memory_id']
        original = plugin.store_audit
        plugin.store_audit = lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError('audit fail'))
        try:
            result = json.loads(plugin.tool_memory_feedback(
                {'memory_id': mem_id, 'outcome': 'accepted'}, self.ctx('gamma')))
        finally:
            plugin.store_audit = original
        self.assertFalse(result['success'])
        conn = plugin._get_conn(self.store)
        lifecycle = conn.execute(
            'SELECT lifecycle FROM memory WHERE id=?', (mem_id,)
        ).fetchone()[0]
        # ADR-0019: remember auto-accepts, so rollback restores 'accepted'.
        self.assertEqual(lifecycle, 'accepted')

    def test_feedback_accepted_is_idempotent_no_rewrite(self):
        # F1 fix: feedback routes through core.accept_memory, so accepting an
        # already-accepted memory is a no-op (returns ok, writes no new
        # lifecycle audit) instead of rewriting the row + audit every call.
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'idempotent feedback candidate'}, self.ctx('gamma')))
        mem_id = out['memory_id']
        conn = plugin._get_conn(self.store)
        audits_before = conn.execute(
            "SELECT COUNT(*) FROM audit_event WHERE memory_id=? AND action='auto_accept'",
            (mem_id,),
        ).fetchone()[0]
        first = json.loads(plugin.tool_memory_feedback(
            {'memory_id': mem_id, 'outcome': 'accepted'}, self.ctx('gamma')))
        self.assertTrue(first['success'], first)
        audits_after = conn.execute(
            "SELECT COUNT(*) FROM audit_event WHERE memory_id=? AND action='auto_accept'",
            (mem_id,),
        ).fetchone()[0]
        # remember already accepted it; feedback must not add another accept audit.
        self.assertEqual(audits_after, audits_before)

    def test_feedback_accepted_leaves_verification_untouched(self):
        # The old raw SQL never wrote verification; the core route must not either.
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'verification probe candidate'}, self.ctx('gamma')))
        mem_id = out['memory_id']
        conn = plugin._get_conn(self.store)
        conn.execute(
            "UPDATE memory SET lifecycle='candidate' WHERE id=?", (mem_id,))
        conn.commit()
        result = json.loads(plugin.tool_memory_feedback(
            {'memory_id': mem_id, 'outcome': 'accepted'}, self.ctx('gamma')))
        self.assertTrue(result['success'], result)
        row = conn.execute(
            'SELECT lifecycle, verification FROM memory WHERE id=?',
            (mem_id,),
        ).fetchone()
        self.assertEqual(row[0], 'accepted')
        self.assertEqual(row[1], 'unverified')

    def test_feedback_audit_uses_iso_z_timestamp(self):
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'feedback audit iso timestamp'}, self.ctx('gamma')))
        mem_id = out['memory_id']
        result = json.loads(plugin.tool_memory_feedback(
            {'memory_id': mem_id, 'outcome': 'stale'}, self.ctx('gamma')))
        self.assertTrue(result['success'], result)
        conn = plugin._get_conn(self.store)
        created_at = conn.execute(
            "SELECT created_at FROM audit_event WHERE memory_id=? AND action='feedback' "
            'ORDER BY id DESC LIMIT 1', (mem_id,)
        ).fetchone()[0]
        self.assertTrue(created_at.endswith('Z'), created_at)

    def test_feedback_cannot_resurrect_rejected_memory(self):
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'terminal rejected feedback claim'}, self.ctx('gamma')))
        mem_id = out['memory_id']
        plugin.tool_memory_reject(
            {'memory_id': mem_id, 'reason': 'wrong'}, self.ctx('gamma'))
        accepted = json.loads(plugin.tool_memory_feedback(
            {'memory_id': mem_id, 'outcome': 'accepted'}, self.ctx('gamma')))
        self.assertFalse(accepted['success'])
        conn = plugin._get_conn(self.store)
        lifecycle = conn.execute(
            'SELECT lifecycle FROM memory WHERE id=?', (mem_id,)
        ).fetchone()[0]
        self.assertEqual(lifecycle, 'rejected')

    def test_feedback_accept_blocked_by_tombstone_from_duplicate_claim(self):
        content = 'duplicate candidate later tombstoned'
        first = json.loads(plugin.tool_memory_remember(
            {'content': content}, self.ctx('gamma')))
        second = json.loads(plugin.tool_memory_remember(
            {'content': content}, self.ctx('alpha')))
        self.assertNotEqual(first['memory_id'], second['memory_id'])
        plugin.tool_memory_reject(
            {'memory_id': second['memory_id'], 'reason': 'wrong'}, self.ctx('alpha'))
        accepted = json.loads(plugin.tool_memory_feedback(
            {'memory_id': first['memory_id'], 'outcome': 'accepted'}, self.ctx('gamma')))
        self.assertFalse(accepted['success'])
        # The duplicate sweep rejects the same-claim row outright, so the
        # feedback fails on the terminal-lifecycle check (fail-closed); the
        # project guard stands behind it for any future re-admission.
        self.assertIn('terminal', accepted['error'])
        conn = plugin._get_conn(self.store)
        lifecycle = conn.execute(
            'SELECT lifecycle FROM memory WHERE id=?', (first['memory_id'],)
        ).fetchone()[0]
        self.assertEqual(lifecycle, 'rejected')
        self.assertIsNotNone(plugin.core._tombstone_active(
            conn, plugin.core.fingerprint(content), 'proj-demo'))

    def test_stale_feedback_does_not_mutate_terminal_memory(self):
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'terminal stale feedback claim'}, self.ctx('gamma')))
        mem_id = out['memory_id']
        plugin.tool_memory_reject(
            {'memory_id': mem_id, 'reason': 'wrong'}, self.ctx('gamma'))
        conn = plugin._get_conn(self.store)
        before = conn.execute(
            'SELECT freshness, updated_at FROM memory WHERE id=?', (mem_id,)
        ).fetchone()
        result = json.loads(plugin.tool_memory_feedback(
            {'memory_id': mem_id, 'outcome': 'stale'}, self.ctx('gamma')))
        self.assertFalse(result['success'])
        after = conn.execute(
            'SELECT freshness, updated_at FROM memory WHERE id=?', (mem_id,)
        ).fetchone()
        self.assertEqual(after, before)

    def test_feedback_accept_respects_owner_private_tombstone(self):
        conn = plugin._get_conn(self.store)
        content = 'gamma private duplicate later rejected'
        first, _ = plugin.core.create_memory(
            conn, 'proj-demo', 'agent-gamma', content, scope='private'
        )
        second, _ = plugin.core.create_memory(
            conn, 'proj-demo', 'agent-gamma', content, scope='private'
        )
        plugin.core.reject(conn, second, 'agent-gamma', 'private wrong claim')
        accepted = json.loads(plugin.tool_memory_feedback(
            {'memory_id': first, 'outcome': 'accepted'}, self.ctx('gamma')))
        self.assertFalse(accepted['success'])
        # Same-lane sweep rejects the duplicate directly; feedback stays
        # fail-closed on the terminal-lifecycle check with the private
        # guard standing behind it.
        self.assertIn('terminal', accepted['error'])
        self.assertEqual(
            conn.execute('SELECT lifecycle FROM memory WHERE id=?', (first,)).fetchone()[0],
            'rejected'
        )
        self.assertIsNotNone(plugin.core._active_tombstone_row(
            conn, plugin.core.fingerprint(content), 'proj-demo',
            scope='private', agent_id='agent-gamma'))

    def test_reject_tombstones_the_claim(self):
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'the port is 4173'},
            self.ctx('gamma')))
        mem_id = out['memory_id']
        rej = json.loads(plugin.tool_memory_reject(
            {'memory_id': mem_id, 'reason': 'wrong port'}, self.ctx('gamma')))
        self.assertTrue(rej['success'])
        again = json.loads(plugin.tool_memory_remember(
            {'content': 'the port is 4173'},
            self.ctx('alpha')))
        self.assertFalse(again['success'])
        self.assertIn('tombstone', again['error'].lower())

    def test_supersede_keeps_history(self):
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'port is 4173'}, self.ctx('gamma')))
        sup = json.loads(plugin.tool_memory_supersede(
            {'memory_id': out['memory_id'], 'new_content': 'port is 4890',
             'reason': 'port migrated'}, self.ctx('gamma')))
        self.assertTrue(sup['success'])
        seen = json.loads(plugin.tool_memory_search(
            {'query': 'port is 4890'}, self.ctx('alpha')))
        self.assertEqual(len(seen['results']), 1)

    def test_feedback_accept_updates_lifecycle(self):
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'wAL mode is required'},
            self.ctx('gamma')))
        fb = json.loads(plugin.tool_memory_feedback(
            {'memory_id': out['memory_id'], 'outcome': 'accepted'}, self.ctx('gamma')))
        self.assertTrue(fb.get('success'), msg=f"feedback failed: {fb}")
        self.assertEqual(fb.get('outcome'), 'accepted')

    def test_feedback_accepted_routes_through_auto_accept_gate(self):
        # Candidate 1: the plugin accepted path owns the conflict gate now.
        # A candidate contradicting live memory is held, not accepted: no
        # accepted feedback audit, row left as-is, clear held response.
        truth = json.loads(plugin.tool_memory_remember(
            {'content': '9router gateway runs on port 20128'},
            self.ctx('gamma')))
        self.assertTrue(truth['success'], truth)
        conn = plugin._get_conn(self.store)
        rival, _ = plugin.core.create_memory(
            conn, 'proj-demo', 'agent-alpha',
            '9router gateway runs on port 8080',
            scope='project', lifecycle='candidate')
        conn.commit()
        fb = json.loads(plugin.tool_memory_feedback(
            {'memory_id': rival, 'outcome': 'accepted'},
            self.ctx('alpha')))
        self.assertTrue(fb.get('success'), msg=f"feedback failed: {fb}")
        self.assertTrue(fb.get('held'), fb)
        rows = dict(conn.execute(
            'SELECT id, lifecycle FROM memory WHERE id IN (?, ?)',
            (truth['memory_id'], rival)).fetchall())
        self.assertEqual(rows[rival], 'candidate')
        self.assertEqual(rows[truth['memory_id']], 'accepted')
        accepted_audits = conn.execute(
            "SELECT COUNT(*) FROM audit_event WHERE memory_id=? "
            "AND action='feedback' AND detail LIKE '%accepted%'",
            (rival,)).fetchone()[0]
        self.assertEqual(accepted_audits, 0)
        holds = conn.execute(
            "SELECT COUNT(*) FROM audit_event WHERE memory_id=? "
            "AND action='contradiction-hold'",
            (rival,)).fetchone()[0]
        self.assertEqual(holds, 1)

    def test_fail_closed_without_membership(self):
        conn = plugin._get_conn(self.store)
        conn.execute("INSERT INTO project (id, name) VALUES ('proj-locked', 'locked')")
        conn.commit()
        locked = {'config': make_config(store_path=self.store, project='locked'),
                  'profile_name': 'gamma'}
        remembered = json.loads(plugin.tool_memory_remember(
            {'content': 'must not bypass membership'}, locked))
        searched = json.loads(plugin.tool_memory_search({'query': 'anything'}, locked))
        self.assertFalse(remembered['success'])
        self.assertFalse(searched['success'])
        self.assertIn('not a member', remembered['error'])
        self.assertIn('not a member', searched['error'])

    def test_mutation_cannot_cross_bound_project(self):
        other_ctx = {'config': make_config(store_path=self.store, project='other',
                                            agent='gamma', auto_join=True),
                     'profile_name': 'gamma'}
        plugin.auto_join(other_ctx)
        other_mem = json.loads(plugin.tool_memory_remember(
            {'content': 'other project fact'}, other_ctx))['memory_id']
        rejected = json.loads(plugin.tool_memory_reject(
            {'memory_id': other_mem, 'reason': 'cross-project attempt'}, self.ctx('gamma')))
        superseded = json.loads(plugin.tool_memory_supersede(
            {'memory_id': other_mem, 'new_content': 'cross-project rewrite'}, self.ctx('gamma')))
        self.assertFalse(rejected['success'])
        self.assertFalse(superseded['success'])
        conn = plugin._get_conn(self.store)
        row = conn.execute('SELECT lifecycle FROM memory WHERE id=?', (other_mem,)).fetchone()
        # ADR-0019: the other-project row was accepted at remember time; the
        # cross-project attempts changed nothing.
        self.assertEqual(row[0], 'accepted')

    def test_auto_backup_creates_snapshot_once_per_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(pathlib.Path(tmp) / 'auto.db')
            plugin.store.open_store(db).close()
            cfg = {'config': make_config(store_path=db, project='bkp',
                                         agent='hermes', auto_join=True),
                   'profile_name': 'hermes'}
            try:
                plugin.auto_join(cfg)
                snaps = list((pathlib.Path(tmp) / 'backups').glob('auto-*.db'))
                self.assertEqual(len(snaps), 1)
                # Second boot inside the freshness window must not pile up copies.
                plugin.auto_join(cfg)
                snaps = list((pathlib.Path(tmp) / 'backups').glob('auto-*.db'))
                self.assertEqual(len(snaps), 1)
            finally:
                plugin.reset_conn()

    def test_auto_backup_respects_opt_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(pathlib.Path(tmp) / 'off.db')
            plugin.store.open_store(db).close()
            cfg = make_config(store_path=db, project='bkp', agent='hermes',
                              auto_join=True)
            cfg['plugins']['memcore']['auto_backup'] = False
            try:
                plugin.auto_join({'config': cfg, 'profile_name': 'hermes'})
                self.assertFalse((pathlib.Path(tmp) / 'backups').exists())
            finally:
                plugin.reset_conn()

    def test_auto_join_audited_once(self):
        cfg = {'config': make_config(store_path=self.store, project='auditjoin',
                                     agent='gamma', auto_join=True),
               'profile_name': 'gamma'}
        plugin.auto_join(cfg)
        plugin.auto_join(cfg)
        conn = plugin._get_conn(self.store)
        n = conn.execute(
            "SELECT COUNT(*) FROM audit_event WHERE action='agent_joined' "
            "AND project_id='proj-auditjoin' AND actor_agent_id='agent-gamma'"
        ).fetchone()[0]
        self.assertEqual(n, 1)

    def test_auto_join_uses_existing_exact_project_uuid(self):
        project_uuid = '12345678-1234-5678-1234-567812345678'
        conn = plugin._get_conn(self.store)
        conn.execute('INSERT INTO project (id,name) VALUES (?,?)', (project_uuid, 'uuid-project'))
        cfg = {'config': make_config(
            store_path=self.store, project=project_uuid,
            agent='uuidagent', auto_join=True),
            'profile_name': 'uuidagent'}
        plugin.auto_join(cfg)
        self.assertIsNotNone(conn.execute(
            'SELECT 1 FROM project_membership WHERE project_id=? AND agent_id=?',
            (project_uuid, 'agent-uuidagent')
        ).fetchone())
        self.assertIsNone(conn.execute(
            'SELECT 1 FROM project WHERE id=?', ('proj-' + project_uuid,)
        ).fetchone())

    def test_auto_join_missing_project_uuid_fails_closed_without_artifacts(self):
        project_uuid = '87654321-4321-8765-4321-876543218765'
        cfg = {'config': make_config(
            store_path=self.store, project=project_uuid,
            agent='missinguuid', auto_join=True),
            'profile_name': 'missinguuid'}
        plugin.auto_join(cfg)
        conn = plugin._get_conn(self.store)
        self.assertIsNone(conn.execute(
            'SELECT 1 FROM agent WHERE id=?', ('agent-missinguuid',)
        ).fetchone())
        self.assertIsNone(conn.execute(
            'SELECT 1 FROM project WHERE id IN (?,?)',
            (project_uuid, 'proj-' + project_uuid)
        ).fetchone())

    def test_auto_join_fails_closed_on_agent_identity_collision(self):
        conn = plugin._get_conn(self.store)
        conn.execute(
            "INSERT INTO agent (id,name,profile_key) "
            "VALUES ('agent-collision','different','different')"
        )
        cfg = {'config': make_config(
            store_path=self.store, project='collision-project',
            agent='collision', auto_join=True),
            'profile_name': 'collision'}
        plugin.auto_join(cfg)
        self.assertIsNone(conn.execute(
            "SELECT 1 FROM project WHERE id='proj-collision-project'"
        ).fetchone())
        self.assertIsNone(conn.execute(
            "SELECT 1 FROM project_membership WHERE agent_id='agent-collision'"
        ).fetchone())
        self.assertEqual(
            conn.execute(
                "SELECT name,profile_key FROM agent WHERE id='agent-collision'"
            ).fetchone(),
            ('different', 'different')
        )

    def test_auto_join_rolls_back_if_audit_fails(self):
        cfg = {'config': make_config(store_path=self.store, project='rollbackjoin',
                                     agent='newbie', auto_join=True),
               'profile_name': 'newbie'}
        original = plugin.store_audit
        plugin.store_audit = lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError('audit fail'))
        try:
            plugin.auto_join(cfg)
        finally:
            plugin.store_audit = original
        conn = plugin._get_conn(self.store)
        self.assertIsNone(conn.execute(
            "SELECT 1 FROM project_membership WHERE project_id='proj-rollbackjoin' "
            "AND agent_id='agent-newbie'"
        ).fetchone())
        self.assertIsNone(conn.execute(
            "SELECT 1 FROM project WHERE id='proj-rollbackjoin'"
        ).fetchone())
        self.assertIsNone(conn.execute(
            "SELECT 1 FROM agent WHERE id='agent-newbie'"
        ).fetchone())

    def test_fail_closed_without_project(self):
        no_project = {'config': {'plugins': {'memcore': {'store_path': self.store}}}}
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'orphan thought'}, no_project))
        self.assertFalse(out['success'])
        self.assertIn('binding', out['error'].lower())

    def test_missing_store_is_a_clear_error(self):
        cfg = make_config(store_path=str(pathlib.Path(self.tmp.name) / 'nope.db'),
                          project='demo')
        out = json.loads(plugin.tool_memory_remember(
            {'content': 'x'}, {'config': cfg, 'profile_name': 'gamma'}))
        self.assertFalse(out['success'])
        self.assertIn('init', out['error'])

    def test_existing_but_incompatible_store_is_not_reported_missing(self):
        future = str(pathlib.Path(self.tmp.name) / 'future.db')
        conn = plugin.store.open_store(future)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) "
            "VALUES ('9999_future', '9999-01-01 00:00:00')"
        )
        conn.close()
        cfg = make_config(store_path=future, project='demo')
        out = json.loads(plugin.tool_memory_search(
            {'query': 'anything'}, {'config': cfg, 'profile_name': 'gamma'}))
        self.assertFalse(out['success'])
        self.assertIn('store open failed', out['error'])
        self.assertIn('invalid migration history', out['error'])
        self.assertIn('9999_future', out['error'])
        self.assertNotIn('run: python -m memcore', out['error'])




class TestStabilizationAdditions(unittest.TestCase):
    """H5/H9 regression additions from the hardening round."""

    def test_semantic_analyzer_fallback_when_jsonschema_missing(self):
        """H5: stdlib schema fallback still rejects governance injection."""
        from semantic_analyzer import HermesSemanticAnalyzer

        class FakeLlm:
            def __init__(self, parsed):
                self.parsed = parsed
                self.calls = []

            def complete_structured(self, **kwargs):
                self.calls.append(kwargs)
                return type('Result', (), {
                    'parsed': dict(self.parsed),
                    'text': json.dumps(self.parsed),
                    'provider': 'fake-host',
                    'model': 'fake-model',
                    'usage': None,
                })()

        good = {
            'verdict': 'ignore',
            'candidate_content': '',
            'confidence': 0.9,
            'rationale': 'Transient detail.',
        }
        llm = FakeLlm(good)
        with mock.patch.dict(sys.modules, {'jsonschema': None}):
            analyzer = HermesSemanticAnalyzer(llm)
            result = analyzer.analyze({})
            self.assertEqual(result['verdict'], 'ignore')
            # A governance field smuggled in by the model is still refused.
            llm.parsed['scope'] = 'project'
            with self.assertRaises(ValueError):
                analyzer.analyze({})
            llm.parsed.pop('scope')
            llm.parsed['confidence'] = 1.5
            with self.assertRaises(ValueError):
                analyzer.analyze({})

    def test_semantic_tools_reuse_cached_thread_connection(self):
        """H9: review tools reuse the per-thread cached handle, no churn."""
        repo_root = pathlib.Path(__file__).resolve().parents[4]
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))
        import native_provider
        from native_provider import MemCoreMemoryProvider, agent_plugin
        from memcore import store

        tmp = tempfile.TemporaryDirectory(prefix='memcore_h9_')
        try:
            db = str(pathlib.Path(tmp.name) / 'memory.db')
            conn = store.open_store(db)
            conn.execute(
                "INSERT INTO project (id, name) VALUES ('proj-demo', 'demo')")
            conn.execute(
                "INSERT INTO agent (id, name, profile_key) "
                "VALUES ('agent-gamma', 'gamma', 'gamma')")
            conn.execute(
                "INSERT INTO project_membership (project_id, agent_id, role) "
                "VALUES ('proj-demo', 'agent-gamma', 'owner')")
            conn.commit()
            conn.close()
            settings = {
                'store_path': db,
                'default_project': 'demo',
                'agent_name': 'gamma',
                'inject': {'budget_chars': 1200, 'max_items': 8},
            }
            config = {'plugins': {'entries': {'memcore': {
                'settings': settings}}}}
            provider = MemCoreMemoryProvider()
            provider._load_config = lambda: config
            provider.initialize('session-h9', hermes_home=tmp.name,
                                platform='cli', agent_identity='gamma')

            opened = []
            real_get_conn = agent_plugin._get_conn

            def counting_get_conn(path):
                handle = real_get_conn(path)
                opened.append(handle)
                return handle

            with mock.patch.object(
                    native_provider.store, 'open_runtime_store',
                    side_effect=AssertionError('per-call store open')):
                with mock.patch.object(
                        agent_plugin, '_get_conn',
                        side_effect=counting_get_conn):
                    first = json.loads(provider.handle_tool_call(
                        'memory_review_queue', {'limit': 1}))
                    second = json.loads(provider.handle_tool_call(
                        'memory_review_queue', {'limit': 1}))
            self.assertTrue(first['success'], first)
            self.assertTrue(second['success'], second)
            self.assertEqual(first['events'], [])
            self.assertGreaterEqual(len(opened), 2)
            self.assertEqual(
                len({id(handle) for handle in opened}), 1,
                'review tools must reuse one cached thread handle')
        finally:
            agent_plugin.reset_conn()
            tmp.cleanup()


class TestRecallBlockHostileInputs(unittest.TestCase):
    """Wave-1: malformed rows / counters must degrade, not crash the builder."""

    @staticmethod
    def row(i, content, scope='project'):
        return (f'mem-{i}', scope, 'accepted', 'source_backed', 'current', content)

    def test_hostile_budget_and_max_items_fall_back_to_defaults(self):
        rows = [self.row(1, 'surviving fact one')]
        for budget in (None, 'abc', float('inf'), float('nan')):
            block = plugin.build_recall_block([], rows, budget_chars=budget)
            self.assertIn('surviving fact one', block, budget)
        for items in (None, 'x', float('inf')):
            block = plugin.build_recall_block([], rows, max_items=items)
            self.assertIn('surviving fact one', block, items)

    def test_malformed_rows_are_skipped_without_crashing(self):
        rows = [self.row(1, 'valid fact alpha'), None, 123, {'a': 1}, 'stringy']
        block = plugin.build_recall_block([], rows)
        self.assertIn('valid fact alpha', block)
        self.assertNotIn('stringy', block)
        self.assertEqual(plugin.build_recall_block([None, 123], None), '')
        self.assertEqual(plugin.build_recall_block(123, None), '')


class TestToolHostilePayloads(ToolTestBase):
    """Wave-1: hostile tool payloads return error JSON — never raise."""

    TOOLS = ('memory_remember', 'memory_search', 'memory_promote',
             'memory_supersede', 'memory_reject', 'memory_feedback')

    @staticmethod
    def handler(name):
        for item in plugin.TOOL_SCHEMAS:
            if item['name'] == name:
                return item['handler']
        raise AssertionError(f'no handler for {name}')

    def test_non_mapping_args_return_error_json(self):
        for name in self.TOOLS:
            handler = self.handler(name)
            for bad in (None, [1, 2], 'x', 123):
                out = json.loads(handler(bad, self.ctx('gamma')))
                self.assertFalse(out['success'], (name, bad))

    def test_wrong_typed_string_args_return_error_json(self):
        cases = {
            'memory_remember': {'content': 123},
            'memory_search': {'query': 123},
            'memory_promote': {'memory_id': 123},
            'memory_supersede': {'memory_id': 123, 'new_content': 'x'},
            'memory_reject': {'memory_id': 123},
            'memory_feedback': {'memory_id': 123, 'outcome': 'accepted'},
        }
        for name, args in cases.items():
            out = json.loads(self.handler(name)(args, self.ctx('gamma')))
            self.assertFalse(out['success'], (name, args))

    def test_native_provider_semantic_tool_hostile_args(self):
        from native_provider import MemCoreMemoryProvider
        provider = MemCoreMemoryProvider()
        for tool in ('memory_review_queue', 'memory_review_decide'):
            for bad in (None, 'not a dict', 123, []):
                out = json.loads(provider.handle_tool_call(tool, bad))
                self.assertFalse(out['success'])
                self.assertIn('error', out)


class TestCtxConfig(unittest.TestCase):
    """An explicit ctx config wins even when empty — no bleed from the live profile."""

    def test_empty_or_invalid_ctx_config_does_not_fall_back_to_live(self):
        with mock.patch.object(plugin, '_load_live_config',
                               side_effect=AssertionError('live config must not be loaded')):
            self.assertEqual(plugin._ctx_cfg({'config': {}}), {})
            self.assertEqual(plugin._ctx_cfg({'config': None}), {})
            self.assertEqual(plugin._ctx_cfg(mock.Mock(config={})), {})

    def test_nonempty_config_is_returned_as_is(self):
        cfg = make_config()
        self.assertIs(plugin._ctx_cfg({'config': cfg}), cfg)


class TestSharedProjectReads(unittest.TestCase):
    """A bound project must not hide the shared baseline (199/217 memories)."""

    def _store(self, tmp, agent_member_of_default=True):
        db = str(pathlib.Path(tmp) / 'shared.db')
        conn = plugin.store.open_store(db)
        conn.execute("INSERT INTO project (id,name) VALUES ('proj-default','default')")
        conn.execute("INSERT INTO project (id,name) VALUES ('proj-bound','bound')")
        conn.execute(
            "INSERT INTO agent (id,name,profile_key) VALUES ('agent-h','hermes','hermes')")
        conn.execute(
            "INSERT INTO project_membership (project_id,agent_id,role) VALUES "
            "('proj-bound','agent-h','owner')")
        if agent_member_of_default:
            conn.execute(
                "INSERT INTO project_membership (project_id,agent_id,role) VALUES "
                "('proj-default','agent-h','owner')")
        conn.commit()
        return conn

    def test_bound_project_also_reads_the_shared_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = self._store(tmp)
            try:
                shared = plugin.core.create_memory(
                    conn, 'proj-default', 'agent-h', 'shared baseline note about widget config',
                    scope='project', lifecycle='accepted')[0]
                local = plugin.core.create_memory(
                    conn, 'proj-bound', 'agent-h', 'bound project note about widget config',
                    scope='project', lifecycle='accepted')[0]
                ids = [r[0] for r in plugin._shared_search_rows(
                    conn, 'agent-h', 'proj-bound', 'widget config', limit=10)]
                self.assertIn(local, ids)
                self.assertIn(shared, ids)
                self.assertLess(ids.index(local), ids.index(shared))
            finally:
                conn.close()

    def test_non_member_never_reads_the_shared_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = self._store(tmp, agent_member_of_default=False)
            try:
                conn.execute(
                    "INSERT INTO agent (id,name,profile_key) VALUES "
                    "('agent-o','other','other')")
                conn.execute(
                    "INSERT INTO project_membership (project_id,agent_id,role) "
                    "VALUES ('proj-default','agent-o','owner')")
                conn.commit()
                shared = plugin.core.create_memory(
                    conn, 'proj-default', 'agent-o', 'shared baseline note about widget config',
                    scope='project', lifecycle='accepted')[0]
                ids = [r[0] for r in plugin._shared_search_rows(
                    conn, 'agent-h', 'proj-bound', 'widget config', limit=10)]
                self.assertNotIn(shared, ids)
            finally:
                conn.close()


if __name__ == '__main__':
    unittest.main()
