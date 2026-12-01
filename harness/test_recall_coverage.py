"""Query-coverage rescore in the fused recall order.

BM25 over OR-of-bigrams cannot tell a row matching the full query phrase from
one matching only common character bigrams, so the right memory can rank
several places down. Coverage is the missing signal; these tests pin it.
"""
import os
import unittest

from memcore import ablation as _ablation
from memcore import recall, store
from memcore.recall import (
    _coverage_terms,
    _query_coverage,
    _rrf_fuse_lanes,
)
from tmp_support import mkdtemp

FULL_FACT = 'คลังสินค้าสาขาหลัก 56 ข้อมูลหน้างาน'
PARTIAL_FACT = 'คลังสินค้า โทนสีเข้ม'
QUERY = 'คลังสินค้า สาขาหลัก'


def _row(mid, content, rank=0.0):
    """Minimal recall row tuple: (id, scope, lifecycle, verification,
    freshness, content, owner, rank, fingerprint)."""
    return (mid, 'project', 'accepted', 'unverified', 'current', content,
            'agent-x', rank, 'fp-' + mid)


class CoverageTermTest(unittest.TestCase):
    def test_terms_include_thai_bigrams_and_drop_short_ascii(self):
        terms = _coverage_terms(QUERY)
        self.assertIn('คลังสินค้า', terms)
        self.assertIn('สาขาหลัก', terms)
        self.assertIn('คล', terms)          # bigram, kept for glued Thai
        self.assertEqual(_coverage_terms('ai gateway'), ['gateway'])  # 'ai' too short


class QueryCoverageTest(unittest.TestCase):
    def setUp(self):
        from memcore import core
        _ablation._reset_ablation_cache()
        self.tmpdir = mkdtemp(self, prefix='memcore_coverage_')
        self.db_path = os.path.join(self.tmpdir, 'cov.db')
        self.conn = store.open_store(self.db_path)
        self.conn.execute(
            "INSERT INTO project (id, name) VALUES ('p1', 'cov')")
        self.conn.execute(
            'INSERT INTO agent (id, name, profile_key) VALUES (?,?,?)',
            ('a1', 'cov', 'cov'))
        self.conn.execute(
            "INSERT INTO project_membership (project_id, agent_id, role) "
            "VALUES ('p1', 'a1', 'owner')")
        self.conn.commit()
        for fact in (FULL_FACT, PARTIAL_FACT):
            core.create_memory(self.conn, 'p1', 'a1', fact,
                               scope='project', lifecycle='accepted')

    def tearDown(self):
        _ablation._reset_ablation_cache()
        try:
            self.conn.close()
        except Exception:
            pass
        for suffix in ('', '-wal', '-shm'):
            try:
                os.unlink(self.db_path + suffix)
            except OSError:
                pass

    def test_full_phrase_row_scores_higher_than_partial_row(self):
        rows = [_row('m1', FULL_FACT), _row('m2', PARTIAL_FACT)]
        cov = _query_coverage(self.conn, QUERY, rows)
        self.assertGreater(cov['m1'], cov['m2'])
        self.assertGreater(cov['m1'], 0.9)
        self.assertLess(cov['m2'], 0.6)


class FusedOrderTest(unittest.TestCase):
    """RRF alone keeps the lexical order; coverage must break that tie."""

    def setUp(self):
        _ablation._reset_ablation_cache()
        self.base = [_row('junk', 'กฎการออกแบบ โทนสีเข้ม ตัวอักษรคม', rank=-2.0),
                     _row('right', FULL_FACT, rank=-6.0)]

    def tearDown(self):
        _ablation._reset_ablation_cache()

    def test_coverage_promotes_the_phrase_match(self):
        coverage = {'junk': 0.2, 'right': 1.0}
        fused = _rrf_fuse_lanes(self.base, [], coverage=coverage)
        self.assertEqual([r[0] for r in fused][0], 'right')

    def test_without_coverage_lexical_order_is_preserved(self):
        fused = _rrf_fuse_lanes(self.base, [])
        self.assertEqual([r[0] for r in fused], ['junk', 'right'])

    def test_ablation_flag_neutralizes_coverage(self):
        os.environ['MEMCORE_ABLATE_COVERAGE'] = '1'
        try:
            _ablation._reset_ablation_cache()
            fused = _rrf_fuse_lanes(
                self.base, [], coverage={'junk': 0.2, 'right': 1.0})
            self.assertEqual([r[0] for r in fused], ['junk', 'right'])
        finally:
            os.environ.pop('MEMCORE_ABLATE_COVERAGE', None)
            _ablation._reset_ablation_cache()


if __name__ == '__main__':
    unittest.main()
