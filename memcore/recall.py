"""
MemCore — recall & search engine.

FTS5 BM25 lexical search, Salience L1 previews, freshness/decay ranking,
and scope-enforced reads.
"""
from __future__ import annotations

import datetime
import math
import os
import sqlite3
import warnings

from . import store
from .write import MemCoreError
from .write import _eval_now_iso
from .write import _membership_role
from .write import _table_cols
from .write import check_source_staleness
from .write import fingerprint
from typing import Any

from .recall_decay import (
    _FRESHNESS_PROJECTION_SQL,
    _freshness_params,
    _has_recall_cols,
    _retention_order,
)

from .recall_lanes import (
    DISTINCT_OVERFETCH,
    _coverage_ablated,
    _decay_ablated,
    _recall_tombstone_guard,
    _run_fts_lane,
    _run_substring_lane,
    _run_summary_lane,
    _search_detail_filter,
)

from .recall_text import (
    _expand_aliases,
    _extract_non_ascii_substr_terms,
    _fts_query,
    _query_tokens,
    _thai_bigrams,
)

from .recall_decay import (
    _DECAY_LAMBDA_DEFAULT,
    _DECAY_SIGMA,
    _DECAY_MU,
    _DECAY_HALF_LIFE_DAYS_BY_TYPE,
    _DECAY_SALIENCE_BY_VERIFICATION,
    _DECAY_SALIENCE_BY_LIFECYCLE,
    _decay_lambda_sql,
    _decay_salience_sql,
    _DECAY_LAMBDA_SQL_M,
    _DECAY_SALIENCE_SQL_M,
    _RETENTION_AGE_SQL_M,
    _RETENTION_ACCESS_SQL_M,
    _RETENTION_EXPR_WITH_RECALL_M,
    _RETENTION_EXPR_NO_RECALL_M,
    _has_recall_cols,
    _retention_order,
    _FRESHNESS_PROJECTION_SQL,
    _freshness_params,
    _LIFECYCLE_ORDER,
    _VERIF_ORDER,
    FRESHNESS_AGING_DAYS,
    FRESHNESS_STALE_DAYS,
)

from .recall_lanes import (
    _recall_tombstone_guard,
    _run_substring_lane,
    _search_detail_filter,
    _run_fts_lane,
    _decay_ablated,
    _run_summary_lane,
    DISTINCT_OVERFETCH,
)

from .recall_text import (
    _FLEET_ALIASES,
    _expand_aliases,
    _thai_bigrams,
    _query_tokens,
    _fts_query,
    _extract_non_ascii_substr_terms,
    MAX_SUBSTR_TERMS,
)




def _require_iso_timestamp(value, field: str):
    """Reject a malformed timestamp instead of reading it as "no data".

    SQLite compares timestamps as strings, so `changed_since='yesterday'`
    matched nothing and a delta sync reported "nothing changed" for a typo.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        datetime.datetime.fromisoformat(text.replace('Z', '+00:00').replace('z', '+00:00'))
    except ValueError:
        raise MemCoreError(
            f'{field} must be an ISO-8601 timestamp (e.g. 2026-01-31T00:00:00Z)')
    return text


def version_at(conn, memory_id, agent_id, as_of):
    """The version of one memory that was valid at a timestamp.

    Point-in-time read: the version whose [valid_from, valid_until) window
    contains as_of. Scope-enforced like every other read. Returns the
    memory_version row or None. Never mutates.
    """
    as_of = _require_iso_timestamp(as_of, 'as_of')
    row = conn.execute(
        'SELECT m.project_id FROM memory m WHERE m.id=?', (memory_id,)
    ).fetchone()
    if row is None:
        return None
    project_id = row[0]
    if _membership_role(conn, project_id, agent_id) is None:
        return None
    v_cols = _table_cols(conn, 'memory_version')
    if 'valid_until' not in v_cols:
        return None
    return conn.execute(
        'SELECT v.id, v.content, v.valid_from, v.valid_until, v.created_by_agent_id '
        'FROM memory_version v JOIN memory m ON m.id = v.memory_id '
        'WHERE v.memory_id = ? '
        "  AND (m.scope = 'project' OR m.owner_agent_id = ?) "
        '  AND datetime(v.valid_from) <= datetime(?) '
        '  AND (v.valid_until IS NULL OR datetime(?) < datetime(v.valid_until)) '
        'ORDER BY datetime(v.valid_from) DESC LIMIT 1',
        (memory_id, agent_id, as_of, as_of),
    ).fetchone()



RECALL_BLOCK_TOKEN_BUDGET = 800  # E12: ceiling for one injected recall block
_RECALL_ROW_META_TOKENS = 12     # per-row header/metadata estimate, as in pack_search_results


def visible_memories(conn, project_id, agent_id, include_disabled=False,
                     include_rejected=False, budget_tokens=RECALL_BLOCK_TOKEN_BUDGET):
    """All memories agent_id may read in project_id, ranked and budget-bounded.

    Scope rule lives in the WHERE clause, never in Python post-filtering:
      project scope -> every member reads it
      private scope -> owner only
    Excludes rejected/superseded/disabled from 'current truth' by default.
    Rows are returned best-first (pinned, then newest) and stop at
    budget_tokens so the recall block cannot overflow the prompt;
    pass budget_tokens=None for the unbounded listing.
    """
    if _membership_role(conn, project_id, agent_id) is None:
        return []
    excluded = ["'superseded'"]
    if not include_rejected:
        excluded.append("'rejected'")
    if not include_disabled:
        excluded.append("'disabled'")
    if include_rejected:
        tombstone_sql = (
            "  AND (m.lifecycle='rejected' OR (" +
            _recall_tombstone_guard('m') + ')) '
        )
    else:
        tombstone_sql = '  AND ' + _recall_tombstone_guard('m') + ' '
    cur = conn.execute(
        'SELECT m.id, m.scope, m.lifecycle, m.verification, m.freshness, '
        '       v.content, m.owner_agent_id, m.type '
        'FROM memory m '
        'JOIN memory_version v ON v.id = m.current_version_id AND v.memory_id = m.id '
        'WHERE m.project_id = ? '
        "  AND (m.scope = 'project' OR m.owner_agent_id = ?) "
        f'  AND m.lifecycle NOT IN ({", ".join(excluded)}) ' +
        tombstone_sql +
        'ORDER BY m.pinned DESC, m.updated_at DESC, m.id ASC',
        (project_id, agent_id)
    )
    return _fit_rows_to_budget(cur.fetchall(), budget_tokens)


def _fit_rows_to_budget(rows, budget_tokens):
    """Keep the highest-ranked rows whose rendered size fits the prompt budget.

    Same convention as pack_search_results: ~4 chars/token plus 12 tokens of
    per-row metadata. Always keeps the first row so one large memory still
    surfaces instead of an empty recall block.
    """
    if not rows or not budget_tokens or budget_tokens <= 0:
        return rows
    kept, used = [], 0
    for row in rows:
        cost = (len(str(row[5] or '')) + 3) // 4 + _RECALL_ROW_META_TOKENS
        if kept and used + cost > budget_tokens:
            break
        kept.append(row)
        used += cost
    return kept



def private_memories(conn, project_id, agent_id):
    """ONLY this agent's private memories in a project. Others' never appear."""
    if _membership_role(conn, project_id, agent_id) is None:
        return []
    cur = conn.execute(
        'SELECT m.id, m.scope, m.owner_agent_id, v.content '
        'FROM memory m '
        'JOIN memory_version v ON v.id = m.current_version_id AND v.memory_id = m.id '
        'WHERE m.project_id = ? '
        "  AND m.scope = 'private' "
        '  AND m.owner_agent_id = ?',
        (project_id, agent_id)
    )
    return cur.fetchall()



#: Memories recalled within this window resist freshness decay.
#: A fact the fleet actually uses stays current; a fact nobody recalls fades
#: on the plain clock. Tuned against the fleet's weekly cadence.
# REINFORCEMENT_WINDOW_DAYS imported from .write


def record_recall(conn, memory_ids) -> int:
    """Bump recall counters for retrieved memories. Best-effort, never raises.

    Called by the tool layer AFTER a successful read-only search, on a
    writable connection — never inside search() itself, which must stay
    safe on read-only handles. Returns the number of rows touched.
    """
    if not memory_ids:
        return 0
    if isinstance(memory_ids, (str, bytes)):
        memory_ids = [memory_ids]
    try:
        raw_ids = list(memory_ids)
    except (TypeError, ValueError):
        return 0
    ids = [m for m in dict.fromkeys(raw_ids) if m and isinstance(m, str)]
    if not ids:
        return 0
    try:
        if not _has_recall_cols(conn):
            return 0
        now = _eval_now_iso()
        touched = 0
        # One statement per 500 ids: SQLite caps host parameters (999 on older
        # builds), and a per-id loop cost a round-trip per hit on the read path.
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ','.join('?' for _ in chunk)
            cur = conn.execute(
                'UPDATE memory SET recall_count = recall_count + 1, '
                f'last_recalled = ? WHERE id IN ({marks})',
                (now, *chunk),
            )
            touched += cur.rowcount
        conn.commit()
        return touched
    except Exception:
        try:
            conn.execute('ROLLBACK')
        except Exception:
            pass
        return 0



def _rrf_fuse_lanes(base_rows, exact_rows, k=60, base_weight=1.0, exact_weight=0.8,
                    *, coverage=None):
    """Reciprocal Rank Fusion (RRF) for multi-lane retrieval.

    Combines primary FTS5 ranking and Unicode substring matching without
    ad-hoc score normalization. Items matching both lanes receive boosted
    priority; high-rank substring matches are not relegated below all FTS hits.

    ``coverage`` ({memory_id: 0..1}, see ``_query_coverage``) adds the missing
    signal BM25 cannot express: how much of the query a row actually contains.
    Without it a row matching two common Thai bigrams ties with one matching
    the full phrase, and RRF preserves whatever order the lexical lane picked.
    """
    if not exact_rows and coverage is None:
        return list(base_rows)
    if not base_rows and coverage is None:
        return list(exact_rows)

    scores = {}
    row_by_id = {}

    for rank, row in enumerate(base_rows):
        mid = row[0]
        row_by_id[mid] = row
        scores[mid] = scores.get(mid, 0.0) + (base_weight / (k + rank + 1))

    for rank, row in enumerate(exact_rows):
        mid = row[0]
        if mid not in row_by_id:
            row_by_id[mid] = row
        scores[mid] = scores.get(mid, 0.0) + (exact_weight / (k + rank + 1))

    if coverage and not _coverage_ablated():
        scores = {
            mid: score + COVERAGE_WEIGHT * coverage.get(mid, 0.0)
            for mid, score in scores.items()
        }

    # Stable sort by RRF score descending; preserve insertion tie-break
    ranked_ids = sorted(scores.keys(), key=lambda x: scores[x], reverse=True)
    return [row_by_id[mid] for mid in ranked_ids]


#: Weight of IDF-weighted query coverage inside the fused score. RRF terms are
#: ~0.01-0.03 per row, so this makes coverage decisive between rows that agree
#: on lane membership, without overriding a row that leads both lanes.
#: Tuned on the probe set in scripts/recall_benchmark.py.
COVERAGE_WEIGHT = 0.05

#: Minimum term length: ASCII needs 3 chars ('ai' would match 'said'), Thai
#: needs 2 (glued script has no spaces to lean on).
_COVERAGE_MIN_ASCII = 3
_COVERAGE_MIN_NON_ASCII = 2


def _coverage_terms(user_query: str) -> list[str]:
    """Distinctive query terms: word tokens + Thai bigrams (the FTS term stream)."""
    terms: list[str] = []
    for tok in _query_tokens(user_query):
        min_len = _COVERAGE_MIN_ASCII if tok.isascii() else _COVERAGE_MIN_NON_ASCII
        if len(tok) >= min_len:
            terms.append(tok)
        terms.extend(_thai_bigrams(tok))
    return list(dict.fromkeys(terms))


def _query_coverage(conn, user_query, rows) -> dict:
    """IDF-weighted share of the query's terms present in each candidate row.

    BM25 cannot distinguish "matches every query token" from "matches two
    common character bigrams", so the lexical lane ranks them together and RRF keeps that
    order. Coverage is the missing signal. df comes from ONE instr scan of
    memory_version (ponytail: substring df, not a tokenizer — a real segmenter
    needs an owner-approved dependency).
    """
    terms = _coverage_terms(user_query)
    if not terms or not rows:
        return {}
    try:
        df_row = conn.execute(
            'SELECT ' + ', '.join(['SUM(instr(content, ?) > 0)'] * len(terms)) +
            ' FROM memory_version', terms).fetchone()
        total = conn.execute('SELECT COUNT(*) FROM memory_version').fetchone()[0]
    except sqlite3.Error:
        return {}
    total = max(1, int(total or 1))
    weights = {}
    for term, df in zip(terms, df_row or ()):
        df = int(df or 0)
        if df == 0:
            continue  # term is absent from the store: no signal either way
        weights[term] = math.log(1.0 + total / df)
    if not weights:
        return {}
    denom = sum(weights.values())
    out = {}
    for row in rows:
        content = str(row[5] or '')
        out[row[0]] = sum(w for t, w in weights.items() if t in content) / denom
    return out


def _store_dir(conn):
    """Directory of the connection's main DB file, or None for :memory:."""
    if conn is None:
        return os.path.expanduser("~/.memcore")
    try:
        for _seq, name, path in conn.execute('PRAGMA database_list'):
            if name == 'main':
                if not path:
                    return None          # in-memory store: nowhere to log
                return os.path.dirname(os.path.abspath(path))
    except sqlite3.Error:
        pass
    return os.path.expanduser("~/.memcore")


def _log_recall_telemetry(project_id, query, result_ids, elapsed_ms, conn=None):
    """Best-effort aggregate telemetry; never persist raw search queries.

    Telemetry lives beside the store it measures, not always in ~/.memcore:
    a scratch store (MEMCORE_DB_PATH / temp file) used by a test or a probe
    must never write into the live owner's usage.jsonl. An in-memory store
    has no file to sit beside, so it logs nothing.
    """
    try:
        import hashlib, os, time, json
        data_dir = os.environ.get("MEMCORE_DATA_DIR")
        if not data_dir:
            data_dir = _store_dir(conn)
        if data_dir is None:
            return
        os.makedirs(data_dir, exist_ok=True)
        log_path = os.path.join(data_dir, "usage.jsonl")
        rec = {
            "schema": "memcore.recall.v1",
            "ts": time.time(),
            "project_id": str(project_id),
            "query_sha256": hashlib.sha256(str(query).encode("utf-8", "replace")).hexdigest(),
            "query_chars": len(str(query)),
            "hit_count": len(result_ids),
            "recalled_ids": list(result_ids)[:20],
            "elapsed_ms": round(elapsed_ms, 2),
        }
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _merge_exact_fallback(base_rows, exact_rows, limit, user_query,
                          query_tok=None, query_numbers=None,
                          query_tokens=None, coverage=None):
    """Merge ranked primary candidates with exact substring fallback rows via RRF.

    C3: collapse across the whole overfetch window, demote contradictory
    rows (numbers, exclusive choices, negated phrases), and only THEN slice
    to ``limit`` — a compatible row from the overfetch window can replace a
    demoted row instead of being cut early.
    ``query_tok``/``query_numbers``/``query_tokens`` may be precomputed by
    search() so the query side of the incompatibility check is analyzed
    exactly once (C2). ``coverage`` is the IDF-weighted query-coverage map
    from ``_query_coverage``.
    """
    merged = _rrf_fuse_lanes(base_rows, exact_rows, coverage=coverage)
    merge_cap = min(500, limit * DISTINCT_OVERFETCH)
    if len(merged) > merge_cap:
        merged = merged[:merge_cap]
    collapsed = _collapse_duplicate_claims(merged, limit=None)
    return _demote_numeric_mismatch(
        user_query, collapsed, query_tok=query_tok,
        query_numbers=query_numbers, query_tokens=query_tokens)[:limit]



#: (path, mtime_ns, size) -> sha256. Recall re-checks source files on every
#: query; hashing an unchanged file is pure waste.
_SOURCE_DIGEST_CACHE: dict[tuple[str, int, int], str] = {}
_SOURCE_DIGEST_CACHE_MAX = 512


def _cached_file_digest(p) -> str:
    """sha256 of a file, re-read only when mtime or size changed.

    shortcut: same-size rewrite inside one mtime tick is not detected, upgrade
    to a content-keyed cache if a filesystem with coarse mtime shows up.
    """
    import hashlib
    st = p.stat()
    key = (str(p), st.st_mtime_ns, st.st_size)
    digest = _SOURCE_DIGEST_CACHE.get(key)
    if digest is None:
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        if len(_SOURCE_DIGEST_CACHE) >= _SOURCE_DIGEST_CACHE_MAX:
            _SOURCE_DIGEST_CACHE.clear()
        _SOURCE_DIGEST_CACHE[key] = digest
    return digest


def _is_single_source_stale(source_file: str | None, source_hash: str | None) -> bool:
    """Read-only SHA-256 check for a single source file (never mutates DB)."""
    if not source_file or not source_hash:
        return False
    import pathlib
    try:
        p = pathlib.Path(source_file)
        if not p.is_absolute() or not p.is_file():
            return False
        return _cached_file_digest(p).lower() != str(source_hash).lower()
    except Exception:
        return False



#: Public alias for single source file staleness check
is_single_source_stale = _is_single_source_stale



def _source_file_is_stale_readonly(conn, memory_ids) -> set[str]:
    """Read-only SHA-256 check for source-backed memories (never mutates DB)."""
    if not memory_ids:
        return set()
    marks = ','.join('?' for _ in memory_ids)
    rows = conn.execute(
        f'SELECT m.id, v.source_file, v.source_hash '
        f'FROM memory m JOIN memory_version v ON v.id = m.current_version_id '
        f'WHERE m.id IN ({marks}) AND v.source_file IS NOT NULL AND v.source_hash IS NOT NULL',
        tuple(memory_ids)
    ).fetchall()
    stale_ids: set[str] = set()
    for mid, source_file, source_hash in rows:
        if _is_single_source_stale(source_file, source_hash):
            stale_ids.add(mid)
    return stale_ids



def _filter_strict_rows(conn, rows):
    """Filter rows to strict authoritative current truth (accepted + current + verified)."""
    if not rows:
        return []
    stale_ids = _source_file_is_stale_readonly(conn, [r[0] for r in rows])
    out = []
    for r in rows:
        # r = (id, scope, lifecycle, verification, freshness, content, owner, rank, fp)
        if r[0] in stale_ids:
            continue
        if len(r) > 2 and r[2] != 'accepted':
            continue
        if len(r) > 3 and r[3] in ('unverified', 'disputed'):
            continue
        if len(r) > 4 and r[4] != 'current':
            continue
        out.append(r)
    return out



def _filter_changed_since(conn, rows, changed_since: str):
    """Filter candidate rows to those updated at or after changed_since."""
    if not rows or not changed_since:
        return rows
    ids = [r[0] for r in rows]
    marks = ','.join('?' for _ in ids)
    qualifying = {
        row[0] for row in conn.execute(
            f'SELECT m.id FROM memory m WHERE m.id IN ({marks}) '
            'AND datetime(m.updated_at) >= datetime(?)',
            (*ids, str(changed_since).strip())
        ).fetchall()
    }
    return [r for r in rows if r[0] in qualifying]



def _search_changed_since_only(conn, project_id, agent_id, changed_since,
                               detail_filter, detail_params, retention_tail,
                               retention_params, now_iso, limit, mode='standard'):
    """Delta query when user_query is empty and changed_since is provided."""
    cur = conn.execute(
        'SELECT m.id, m.scope, m.lifecycle, m.verification, '
        '       ' + _FRESHNESS_PROJECTION_SQL + ' AS freshness, '
        '       v.content, m.owner_agent_id, 0.0 AS rank, '
        '       m.claim_fingerprint '
        'FROM memory m '
        'JOIN memory_version v ON v.id = m.current_version_id AND v.memory_id = m.id '
        'WHERE m.project_id = ? '
        "  AND (m.scope = 'project' OR m.owner_agent_id = ?) "
        "  AND m.lifecycle IN ('candidate', 'accepted', 'conflict') "
        '  AND datetime(m.updated_at) >= datetime(?) '
        '  AND ' + _recall_tombstone_guard('m') + ' ' + detail_filter +
        'ORDER BY m.pinned DESC, ' +
        "CASE m.lifecycle WHEN 'accepted' THEN 0 WHEN 'conflict' THEN 1 ELSE 2 END, " +
        "CASE m.verification WHEN 'user_authoritative' THEN 0 WHEN 'runtime_verified' THEN 1 WHEN 'source_backed' THEN 2 ELSE 3 END, " +
        "CASE m.freshness WHEN 'current' THEN 0 WHEN 'aging' THEN 1 ELSE 2 END" +
        retention_tail + ', m.updated_at DESC, m.id ASC LIMIT ?',
        _freshness_params(now_iso) +
        (project_id, agent_id, str(changed_since).strip()) + detail_params +
        tuple(retention_params) + (limit,)
    )
    rows = cur.fetchall()
    if mode == 'strict':
        rows = _filter_strict_rows(conn, rows)
    return rows[:limit]



def _search_historical(conn, project_id, agent_id, user_query, raw_query,
                       detail_filter, detail_params, now_iso, limit,
                       as_of=None, changed_since=None):
    """Point-in-time (as_of) or full bitemporal version search (mode='historical')."""
    v_cols = _table_cols(conn, 'memory_version')
    has_valid_until = 'valid_until' in v_cols
    has_wtu = 'when_to_use' in v_cols
    tokens = [
        t.lower() for t in dict.fromkeys(_query_tokens(raw_query))
        if len(t) >= 2
    ][:16]
    where_extra = ''
    extra_params: list[Any] = []
    if as_of is not None:
        ts = str(as_of).strip()
        if has_valid_until:
            where_extra += (
                '  AND datetime(v.valid_from) <= datetime(?) '
                '  AND (v.valid_until IS NULL OR datetime(?) < datetime(v.valid_until)) '
            )
            extra_params.extend([ts, ts])
        else:
            where_extra += '  AND datetime(v.valid_from) <= datetime(?) '
            extra_params.append(ts)
    if changed_since is not None:
        where_extra += '  AND datetime(v.valid_from) >= datetime(?) '
        extra_params.append(str(changed_since).strip())
    if tokens:
        if has_wtu:
            token_clauses = [
                '(instr(lower(v.content), ?) > 0 OR (v.when_to_use IS NOT NULL AND instr(lower(v.when_to_use), ?) > 0))'
                for _ in tokens
            ]
            where_extra += '  AND (' + ' OR '.join(token_clauses) + ') '
            for t in tokens:
                extra_params.extend([t, t])
        else:
            token_clauses = ['instr(lower(v.content), ?) > 0' for _ in tokens]
            where_extra += '  AND (' + ' OR '.join(token_clauses) + ') '
            for t in tokens:
                extra_params.append(t)

    lifecycle_sql = (
        "CASE WHEN v.id = m.current_version_id THEN m.lifecycle ELSE 'superseded' END"
        if as_of is None else 'm.lifecycle'
    )
    freshness_sql = (
        "CASE WHEN v.id = m.current_version_id THEN " + _FRESHNESS_PROJECTION_SQL + " ELSE 'historical' END"
        if as_of is None else "'current'"
    )
    fresh_params = _freshness_params(now_iso) if as_of is None else ()
    cur = conn.execute(
        'SELECT m.id, m.scope, ' + lifecycle_sql + ' AS lifecycle, m.verification, '
        '       ' + freshness_sql + ' AS freshness, '
        '       v.content, m.owner_agent_id, 0.0 AS rank, '
        '       m.claim_fingerprint, v.valid_from, v.id '
        'FROM memory_version v '
        'JOIN memory m ON m.id = v.memory_id '
        'WHERE m.project_id = ? '
        "  AND (m.scope = 'project' OR m.owner_agent_id = ?) "
        "  AND m.lifecycle NOT IN ('rejected', 'disabled') " +
        where_extra + detail_filter +
        'ORDER BY CASE WHEN v.id = m.current_version_id THEN 0 ELSE 1 END, '
        'datetime(v.valid_from) DESC, m.id ASC LIMIT ?',
        fresh_params + (project_id, agent_id) + tuple(extra_params) + detail_params + (limit * 2,)
    )
    out = []
    for row in cur.fetchall():
        mid, scope, lc, verif, fresh, content, owner, rank, fp, _vf, _vid = row
        ver_fp = fingerprint(content)
        # Ensure active tombstones still block rejected claims unless searching historical versions explicitly
        if as_of is not None:
            tomb = conn.execute(
                'SELECT 1 FROM tombstone t WHERE t.claim_fingerprint = ? '
                'AND t.overridden_by IS NULL '
                "AND t.reason NOT LIKE 'corrected:%' "
                'AND datetime(t.created_at) <= datetime(?) '
                'AND (t.scope = \'global\' OR t.scope = ?)',
                (ver_fp, str(as_of).strip(), project_id)
            ).fetchone()
            if tomb is not None:
                continue
        out.append((mid, scope, lc, verif, fresh, content, owner, rank, ver_fp))
        if len(out) >= limit:
            break
    return out



def search(conn, project_id, agent_id, query, limit=20,
           scope_detail=None, *,
           mode: str = 'standard', as_of: str | None = None,
           changed_since: str | None = None, topics: list | None = None):
    """FTS5 lexical search over memory content, scope-enforced in SQL.

    Deterministic rank: FTS bm25 + pinned + lifecycle/verification/freshness
    + continuous retention (salience * exp(-lambda*age) + reinforcement),
    then updated_at/id tie-breaks. MEMCORE_ABLATE_DECAY=1 neutralizes
    exactly the retention term (legacy CASE+bm25 ordering).
    For non-ASCII queries, try an exact Unicode substring match first because
    SQLite unicode61 does not segment Thai/CJK natural-language words well.

    scope_detail narrows to one private subdivision (e.g. 'skill:x'); None
    means no narrowing. Project-scope rows never carry a detail tag.
    mode supports 'standard' (default), 'strict' (accepted + current + non-disputed),
    and 'historical' (includes superseded versions or point-in-time as_of).
    topics optionally narrows results to memories attached to any of the given
    global topic slugs (post-filtered; project/scope isolation is untouched).
    """
    try:
        limit = int(limit)
    except (TypeError, ValueError, OverflowError):
        raise MemCoreError('search limit must be an integer')
    if limit < 1:
        raise MemCoreError('search limit must be >= 1')
    limit = min(limit, 500)
    as_of = _require_iso_timestamp(as_of, 'as_of')
    changed_since = _require_iso_timestamp(changed_since, 'changed_since')
    import time
    t0 = time.perf_counter()
    mode_norm = str(mode or 'standard').strip().lower()
    if mode_norm not in ('standard', 'strict', 'historical'):
        raise MemCoreError(f'invalid search mode: {mode}; must be standard|strict|historical')

    user_query = str(query or '').strip()
    if len(user_query) > 2000:
        user_query = user_query[:1000].rstrip() + ' ' + user_query[-999:].lstrip()
    has_query = bool(user_query and any(c.isalnum() for c in user_query))

    def _finish(rows):
        _log_recall_telemetry(
            project_id, user_query, [r[0] for r in rows],
            (time.perf_counter() - t0) * 1000, conn=conn,
        )
        return rows

    if not has_query and as_of is None and changed_since is None and mode_norm != 'historical':
        return _finish([])

    now_iso = _eval_now_iso()
    retention_expr, retention_params = _retention_order(
        conn, not _decay_ablated(), alias='m')
    retention_tail = (
        (', ' + retention_expr + ' DESC') if retention_expr else '')
    raw_query = _expand_aliases(user_query) if has_query else ''
    if _membership_role(conn, project_id, agent_id) is None:
        return _finish([])
    detail_filter, detail_params = _search_detail_filter(conn, scope_detail)
    if detail_filter is None:
        return _finish([])

    if as_of is not None or mode_norm == 'historical':
        if not has_query and as_of is None and changed_since is None:
            return _finish([])
        return _finish(_search_historical(
            conn, project_id, agent_id, user_query, raw_query,
            detail_filter, detail_params, now_iso, limit,
            as_of=as_of, changed_since=changed_since
        ))

    if not has_query and changed_since is not None:
        return _finish(_search_changed_since_only(
            conn, project_id, agent_id, changed_since,
            detail_filter, detail_params, retention_tail,
            retention_params, now_iso, limit, mode=mode_norm
        ))

    substr_terms = _extract_non_ascii_substr_terms(user_query)

    match_expr = _fts_query(raw_query)
    fts_rows = []
    if match_expr:
        fts_rows = _run_fts_lane(
            conn, project_id, agent_id, match_expr, detail_filter,
            detail_params, retention_tail, retention_params, now_iso,
            min(500, limit * DISTINCT_OVERFETCH)
        )

    # Lane 3.4: Situational trigger (when_to_use / v.summary) lane
    summary_rows = _run_summary_lane(
        conn, project_id, agent_id, raw_query, detail_filter,
        detail_params, retention_tail, retention_params, now_iso, limit
    )
    if summary_rows:
        seen_fts = {r[0] for r in fts_rows}
        for sr in summary_rows:
            if sr[0] not in seen_fts:
                fts_rows.append(sr)
                seen_fts.add(sr[0])

    # Substring lane runs ONLY as a fallback, and only when the ranked lane did
    # not already supply enough DISTINCT claims.
    exact_rows = []
    if substr_terms and len({row[8] for row in fts_rows}) < limit:
        exact_rows = _run_substring_lane(
            conn, project_id, agent_id, substr_terms, detail_filter,
            detail_params, retention_tail, retention_params, now_iso, limit)

    if not fts_rows and not exact_rows:
        return _finish([])
    # Query-side analysis for the demotion pass: computed once here, so the
    # incompatibility check never re-tokenizes the query per row (C2).
    from memcore import contradiction as _qd
    query_tokens = _qd._tokens(user_query)
    query_tok = set(query_tokens)
    query_numbers = _qd.numbers(user_query)

    fetch_cap = limit * 2 if (mode_norm == 'strict' or changed_since is not None) else limit
    coverage = _query_coverage(
        conn, user_query, list(fts_rows) + list(exact_rows))
    results = _merge_exact_fallback(
        fts_rows, exact_rows, fetch_cap, user_query,
        query_tok=query_tok, query_numbers=query_numbers,
        query_tokens=query_tokens, coverage=coverage)

    if results:
        stale_ids = _source_file_is_stale_readonly(conn, [r[0] for r in results])
        if stale_ids:
            refreshed = []
            for r in results:
                if r[0] in stale_ids and len(r) > 4:
                    r_list = list(r)
                    r_list[4] = 'stale'
                    refreshed.append(tuple(r_list))
                else:
                    refreshed.append(r)
            results = refreshed

    if changed_since is not None:
        results = _filter_changed_since(conn, results, changed_since)
    if mode_norm == 'strict':
        results = _filter_strict_rows(conn, results)
    if topics:
        topic_ids = [str(t).strip().lower().strip('/') for t in topics if str(t or '').strip()]
        if topic_ids and store._table_exists(conn, 'memory_topic'):
            # Post-filter: keep rows whose memory_id is attached to any topic slug.
            qmarks = ",".join("?" * len(topic_ids))
            keep = {
                r[0] for r in conn.execute(
                    f"SELECT DISTINCT mt.memory_id FROM memory_topic mt "
                    f"JOIN knowledge_topic kt ON kt.id = mt.topic_id "
                    f"WHERE kt.id IN ({qmarks})",
                    topic_ids,
                ).fetchall()
            }
            results = [r for r in results if r[0] in keep] if keep else []
    final_res = results[:limit]
    return _finish(final_res)



def finalize_recall(conn, rows):
    """Apply recall side effects and freshness labels to already selected rows.

    Shared by the SDK recall path and integrations that assemble rows from
    more than one governed source, such as pinned plus query-matched memories.
    Best-effort writes ensure read-only queries still return their candidates.
    """
    rows = list(rows or [])
    if not rows:
        return []

    recall_ids = [r[0] for r in rows]
    flipped = set()
    try:
        record_recall(conn, recall_ids)
        flipped = set(check_source_staleness(conn, recall_ids))
    except Exception:
        # Best-effort: failures on read-only databases or temporary locks
        # must never break memory retrieval for the caller.
        pass
    out = []
    for r in rows:
        row_list = list(r)
        if len(row_list) > 4 and row_list[0] in flipped:
            row_list[4] = 'stale'
        if len(row_list) > 5:
            out.append(tuple(row_list))
        else:
            out.append(r)
    return out



def recall(conn, project_id, agent_id, query, limit=20,
           scope_detail=None, get_head=None, repo_root=None,
           *, mode: str = 'standard', as_of: str | None = None,
           changed_since: str | None = None, topics: list | None = None):
    """The unified, deep memory recall lifecycle.

    Encapsulates candidate search, access reinforcement, source staleness
    verification, and final freshness resolution into a single interface.
    Returns list of candidate tuples with finalized freshness state.

    .. deprecated:: 2.12
       ``get_head`` and ``repo_root`` are ignored compatibility arguments and
       emit a DeprecationWarning when supplied. Source-file SHA-256 hashes
       determine staleness. They will be removed in 3.0.
    """
    if get_head is not None or repo_root is not None:
        warnings.warn(
            "get_head/repo_root are deprecated and ignored; source-file SHA-256 "
            "determines freshness. Removed in 3.0.",
            FutureWarning,
            stacklevel=2,
        )
    rows = search(
        conn, project_id, agent_id, query, limit=limit,
        scope_detail=scope_detail,
        mode=mode, as_of=as_of, changed_since=changed_since, topics=topics
    )
    finalized = finalize_recall(conn, rows)
    if str(mode or 'standard').strip().lower() == 'strict':
        finalized = [r for r in finalized if len(r) > 4 and r[2] == 'accepted' and r[4] == 'current']
    return finalized



def _collapse_duplicate_claims(rows, limit=None):
    """Keep the first (best-ranked) copy of each claim; fold the rest behind it.

    The fleet corroborates by re-writing the same claim from several agents, so
    one true fact arrives as N identical rows. Without this the result window
    fills with copies of a single fact and the remaining slots carry nothing new
    — measured on the live store, ``HERMES_PROFILE`` returned 4 rows carrying 1
    distinct claim. Folding is stable: the canonical (best-ranked) copy keeps
    its position and every duplicate moves behind all distinct claims, so no
    claim is ever lost and ranking order is preserved.
    """
    rows = list(rows or [])
    if len(rows) < 2:
        return rows[:limit] if limit else rows
    keep = []
    folded = []
    seen = set()
    for row in rows:
        fp = row[8] if len(row) > 8 else None
        if not fp:
            try:
                fp = fingerprint(
                    ' '.join(str(row[5] if len(row) > 5 else row).split()))
            except Exception:
                fp = None
        if fp is not None:
            if fp in seen:
                folded.append(row)
                continue
            seen.add(fp)
        keep.append(row)
    out = keep + folded
    return out[:limit] if limit else out



def _demote_numeric_mismatch(query, rows, query_tok=None, query_numbers=None,
                             query_tokens=None):
    """Stable-partition hits whose content contradicts the query's values.

    A query naming a concrete value ("port 8080", "page size 100") should not
    lead with a memory stating a different value for the same subject. Lexical
    recall has no polarity, so demotion uses three surface signals: disjoint
    standalone numbers, exclusive-choice members, and a contiguous phrase the
    fact explicitly negates ("A B does not ...") while the query affirms it.

    Only reorders rows it actually demotes; ties keep their original order, so
    an unrelated hit can never be pushed above a row that merely mentions a
    number by accident (e.g. "9router", "v1") — those share no standalone
    digits with the query and stay put.

    A window whose rows are ALL demoted has no compatible answer: leading (or
    only) with a contradiction reads as confirmation of the wrong value, so
    it collapses to [] instead. A single demoted candidate therefore yields
    nothing rather than a wrong-value hit.

    ``query_tok``/``query_numbers``/``query_tokens`` may be precomputed once
    by the caller: the per-row check never re-tokenizes the query (C2).
    """
    rows = list(rows or [])
    if not rows:
        return rows
    from memcore import contradiction as _cd
    if query_tokens is None:
        query_tokens = _cd._tokens(query)
    if query_numbers is None:
        query_numbers = _cd.numbers(query)
    if query_tok is None:
        query_tok = set(query_tokens)
    phrase_pairs = _cd._query_phrase_pairs(query_tokens)
    choice_sets = [excl for excl in _cd._EXCLUSIVE_SETS if query_tok & excl]
    # Numeric demotion needs numbers on the query side; the incompatibility
    # check below additionally fires on exclusive-choice words or a negated
    # query phrase, so a query without numbers still proceeds when either of
    # those signals is present. Phrase demotion only applies to affirmative
    # queries (a negated query already states what it expects).
    phrase_active = bool(phrase_pairs) and _cd.polarity(query) == 0
    if not query_numbers and not choice_sets and not phrase_active:
        return rows
    keep, demoted = [], []
    for row in rows:
        content = row[5] if len(row) > 5 else row
        if query_numbers:
            row_numbers = _cd.numbers(content)
            if _cd._numbers_disagree(query_numbers, row_numbers):
                demoted.append(row)
                continue
        # Cheap pre-screen before the token-level check: a row can only fire
        # via an exclusive member substring or a negative marker; skipping
        # the rest avoids tokenizing every candidate row.
        if not _cd._row_may_contradict(content, bool(choice_sets), phrase_active):
            keep.append(row)
            continue
        if _cd.query_fact_incompatible(
                query, content, query_tok=query_tok,
                query_numbers=query_numbers, phrase_pairs=phrase_pairs,
                query_tokens=query_tokens, choice_sets=choice_sets):
            demoted.append(row)
        else:
            keep.append(row)
    if not keep:
        return []
    return keep + demoted



def conflict_memories(conn, project_id, agent_id):
    """Readable conflict memories for one member; private scope never leaks."""
    if _membership_role(conn, project_id, agent_id) is None:
        return []
    cur = conn.execute(
        'SELECT m.id, m.owner_agent_id, v.content '
        'FROM memory m '
        'JOIN memory_version v ON v.id = m.current_version_id AND v.memory_id = m.id '
        "WHERE m.project_id = ? AND m.lifecycle = 'conflict' "
        "  AND (m.scope='project' OR m.owner_agent_id=?) "
        '  AND ' + _recall_tombstone_guard('m') + ' '
        'ORDER BY m.updated_at DESC, m.id ASC',
        (project_id, agent_id)
    )
    return cur.fetchall()



def superseded_history(conn, memory_id, agent_id):
    """Readable versions of one memory, oldest first; scope enforced in SQL."""
    if not isinstance(memory_id, str) or not isinstance(agent_id, str):
        return []
    cur = conn.execute(
        'SELECT v.id, v.content, v.created_at, v.supersedes_version_id '
        'FROM memory m JOIN memory_version v ON v.memory_id=m.id '
        'WHERE m.id=? '
        '  AND EXISTS (SELECT 1 FROM project_membership pm '
        '              WHERE pm.project_id=m.project_id AND pm.agent_id=?) '
        "  AND (m.scope='project' OR m.owner_agent_id=?) "
        'ORDER BY v.created_at ASC, v.rowid ASC',
        (memory_id, agent_id, agent_id)
    )
    return cur.fetchall()



def get_memories(conn, project_id, agent_id, memory_ids, *,
                 include_history=False, include_evidence=False,
                 record_access=True):
    """Layer-3 progressive disclosure: fetch full governed records by ID list.

    Enforces SQL WHERE project membership, private-scope ownership, and active
    tombstone guards. Performs live read-time SHA-256 provenance checks on
    source_file-backed rows and preserves caller ID order.
    """
    if not memory_ids or not isinstance(memory_ids, (list, tuple, set)):
        return []
    if _membership_role(conn, project_id, agent_id) is None:
        return []
    clean_ids = []
    seen = set()
    for mid in memory_ids:
        if isinstance(mid, str):
            s = mid.strip()
            if s and s not in seen:
                seen.add(s)
                clean_ids.append(s)
    if not clean_ids:
        return []
    clean_ids = clean_ids[:50]
    placeholders = ','.join('?' for _ in clean_ids)
    v_cols = _table_cols(conn, 'memory_version')
    wtu_col = 'v.when_to_use' if 'when_to_use' in v_cols else 'NULL'
    now_iso = _eval_now_iso()
    cur = conn.execute(
        'SELECT m.id, m.scope, m.lifecycle, m.verification, '
        '       ' + _FRESHNESS_PROJECTION_SQL + ' AS freshness, '
        f'       v.content, m.owner_agent_id, m.type, {wtu_col} AS when_to_use, '
        '       v.source_file, v.source_commit, v.source_hash, '
        '       v.valid_from, v.valid_until, m.pinned, m.critical, '
        '       COALESCE(m.recall_count, 0), m.updated_at '
        'FROM memory m '
        'JOIN memory_version v ON v.id = m.current_version_id AND v.memory_id = m.id '
        f'WHERE m.project_id = ? AND m.id IN ({placeholders}) '
        "  AND (m.scope = 'project' OR m.owner_agent_id = ?) "
        '  AND ' + _recall_tombstone_guard('m'),
        _freshness_params(now_iso) + (project_id, *clean_ids, agent_id),
    )
    by_id = {}
    for row in cur.fetchall():
        (mid, scope, lifecycle, verification, freshness, content, owner,
         mtype, when_to_use, source_file, source_commit, source_hash,
         valid_from, valid_until, pinned, critical, recall_count, updated_at) = row
        effective_freshness = freshness
        if source_file and _is_single_source_stale(source_file, source_hash):
            effective_freshness = 'stale'
        item = {
            'id': mid,
            'scope': scope,
            'lifecycle': lifecycle,
            'verification': verification,
            'freshness': effective_freshness,
            'type': mtype,
            'content': content,
            'when_to_use': when_to_use,
            'owner': owner,
            'source_file': source_file,
            'source_commit': source_commit,
            'source_hash': source_hash,
            'valid_from': valid_from,
            'valid_until': valid_until,
            'pinned': bool(pinned),
            'critical': bool(critical),
            'recall_count': int(recall_count or 0),
            'updated_at': updated_at,
        }
        if include_history:
            hist = superseded_history(conn, mid, agent_id)
            item['history'] = [
                {
                    'version_id': h[0],
                    'content': h[1],
                    'created_at': h[2],
                    'supersedes_version_id': h[3],
                }
                for h in hist
            ]
        if include_evidence:
            ev_rows = conn.execute(
                'SELECT e.id, e.kind, e.source_uri, e.source_label, e.authority, '
                '       el.relation, e.captured_at '
                'FROM evidence_link el '
                'JOIN evidence e ON e.id = el.evidence_id '
                'JOIN memory m ON m.current_version_id = el.memory_version_id '
                'WHERE m.id = ? ORDER BY e.captured_at ASC',
                (mid,),
            ).fetchall()
            item['evidence'] = [
                {
                    'id': er[0],
                    'kind': er[1],
                    'source_uri': er[2],
                    'source_label': er[3],
                    'authority': er[4],
                    'relation': er[5],
                    'captured_at': er[6],
                }
                for er in ev_rows
            ]
        by_id[mid] = item

    ordered = [by_id[mid] for mid in clean_ids if mid in by_id]
    if record_access and ordered:
        try:
            with store.write_tx(conn):
                for item in ordered:
                    conn.execute(
                        'UPDATE memory SET recall_count = COALESCE(recall_count, 0) + 1, '
                        'last_recalled = ? WHERE id = ?',
                        (now_iso, item['id']),
                    )
                    item['recall_count'] += 1
        except (sqlite3.OperationalError, store.StoreError):
            pass
    return ordered



def pack_search_results(results, max_tokens=None, preview_chars=180):
    """Pack search result dicts within a token budget using progressive disclosure.

    When max_tokens is None or <= 0, returns results unchanged.
    Otherwise estimates token cost (~4 chars/token + 12 metadata tokens/row).
    Full rows that fit are kept in full; rows whose full body would exceed the
    remaining budget are downgraded to a Salience L1 preview if the preview fits.
    """
    if not results or max_tokens is None:
        return list(results or [])
    try:
        budget_tok = int(max_tokens)
    except (TypeError, ValueError):
        return list(results)
    if budget_tok <= 0:
        return list(results)

    p_chars = min(max(int(preview_chars or 180), 40), 500)
    packed = []
    used_tok = 0
    meta_overhead_tok = 12

    def _est_tokens(text):
        return max(1, (len(str(text or '')) + 3) // 4)

    def _make_preview(raw_text, limit_chars):
        collapsed = ' '.join(str(raw_text or '').split())
        if len(collapsed) <= limit_chars:
            return collapsed, False
        cut = collapsed[:limit_chars]
        sp = cut.rfind(' ')
        if sp > limit_chars // 2:
            cut = cut[:sp]
        return cut.rstrip() + '…', True

    for idx, item in enumerate(results):
        row = dict(item)
        raw_content = str(row.get('content') or '')
        full_cost = meta_overhead_tok + _est_tokens(raw_content)
        if used_tok + full_cost <= budget_tok:
            row['estimated_tokens'] = full_cost
            packed.append(row)
            used_tok += full_cost
            continue
        # Try downgrading to preview if remaining budget can hold a preview
        rem_tok = budget_tok - used_tok - meta_overhead_tok
        if rem_tok >= 10:
            avail_chars = min(p_chars, rem_tok * 4)
            if avail_chars >= 40:
                prev_text, trunc = _make_preview(raw_content, avail_chars)
                prev_cost = meta_overhead_tok + _est_tokens(prev_text)
                row['content'] = prev_text
                row['content_truncated'] = True if trunc or len(prev_text) < len(raw_content) else bool(row.get('content_truncated'))
                row['estimated_tokens'] = prev_cost
                packed.append(row)
                used_tok += prev_cost
                continue
        if idx == 0 and not packed:
            # Always emit at least the top-1 hit, truncated to fit budget
            avail_chars = max(40, max(1, budget_tok - meta_overhead_tok) * 4)
            prev_text, trunc = _make_preview(raw_content, avail_chars)
            row['content'] = prev_text
            row['content_truncated'] = True if trunc or len(prev_text) < len(raw_content) else bool(row.get('content_truncated'))
            row['estimated_tokens'] = meta_overhead_tok + _est_tokens(prev_text)
            packed.append(row)
        break
    return packed


def query_triples(conn, project_id: str, subject: str | None = None,
                  predicate: str | None = None, object_: str | None = None,
                  active_only: bool = True, scope: str | None = "project",
                  agent_id: str | None = None) -> list[dict]:
    """Query knowledge triples with MemCore canonical governance.

    active_only=True filters to triples whose parent memory is currently 'accepted'
    and where the triple's version matches the memory's current_version_id.
    Default scope='project' (all project-visible rows). Private rows are only
    returned when scope='private' AND agent_id matches the owner; scope='private'
    without agent_id returns [] (never silently broaden).
    """
    if not store._table_exists(conn, 'memory_triple'):
        return []

    query = """
        SELECT mt.id, mt.memory_id, mt.version_id, mt.subject, mt.predicate, mt.object,
               mt.created_at, m.project_id, m.lifecycle, m.verification, m.freshness,
               m.scope, m.owner_agent_id
        FROM memory_triple mt
        JOIN memory m ON mt.memory_id = m.id
        WHERE m.project_id = ?
    """
    params = [project_id]
    if scope == 'private' and agent_id is None:
        return []
    if scope is not None:
        query += " AND m.scope = ?"
        params.append(scope)
        if scope == 'private':
            query += " AND m.owner_agent_id = ?"
            params.append(agent_id)
    else:
        if agent_id is not None:
            query += " AND (m.scope = 'project' OR (m.scope = 'private' AND m.owner_agent_id = ?))"
            params.append(agent_id)
        else:
            query += " AND m.scope = 'project'"
    if active_only:
        query += (
            " AND m.lifecycle NOT IN ('rejected', 'disabled', 'superseded') "
            "AND m.current_version_id = mt.version_id "
            "AND " + _recall_tombstone_guard('m')
        )
    if subject is not None:
        query += " AND mt.subject = ?"
        params.append(subject)
    if predicate is not None:
        query += " AND mt.predicate = ?"
        params.append(predicate)
    if object_ is not None:
        query += " AND mt.object = ?"
        params.append(object_)
    query += " ORDER BY mt.created_at DESC"

    rows = conn.execute(query, params).fetchall()
    results = []
    for r in rows:
        results.append({
            "id": r[0],
            "memory_id": r[1],
            "version_id": r[2],
            "subject": r[3],
            "predicate": r[4],
            "object": r[5],
            "created_at": r[6],
            "project_id": r[7],
            "lifecycle": r[8],
            "verification": r[9],
            "freshness": r[10],
            "scope": r[11],
            "owner_agent_id": r[12],
        })
    return results


def list_memories(conn, project_id, agent_id, *, scope=None, lifecycle=None,
                  memory_type=None, verification=None, freshness=None,
                  limit=20, offset=0, topics: list | None = None):
    """Browse memories this agent may read, newest first. Scope-enforced.

    Default hides terminal states (superseded/rejected/disabled) unless
    ``lifecycle`` is given explicitly. Returns dict rows with full content and
    a ``tombstoned`` flag; an empty list means empty or unauthorized project.
    topics optionally narrows to memories attached to any of the given slugs.
    """
    if _membership_role(conn, project_id, agent_id) is None:
        return []
    try:
        limit = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        limit = 20
    try:
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        offset = 0
    where = ["m.project_id = ?", "(m.scope = 'project' OR m.owner_agent_id = ?)"]
    params = [project_id, agent_id]
    for col, val in (('m.scope', scope), ('m.lifecycle', lifecycle),
                     ('m.type', memory_type), ('m.verification', verification),
                     ('m.freshness', freshness)):
        if val:
            where.append(f'{col} = ?')
            params.append(val)
    if not lifecycle:
        where.append("m.lifecycle NOT IN ('superseded','rejected','disabled')")
    if topics:
        topic_ids = [str(t).strip().lower().strip('/') for t in topics if str(t or '').strip()]
        if topic_ids and store._table_exists(conn, 'memory_topic'):
            qmarks = ",".join("?" * len(topic_ids))
            where.append(f"m.id IN (SELECT DISTINCT mt.memory_id FROM memory_topic mt "
                         f"JOIN knowledge_topic kt ON kt.id = mt.topic_id "
                         f"WHERE kt.id IN ({qmarks}))")
            params.extend(topic_ids)
    rows = conn.execute(
        'SELECT m.id, m.scope, m.lifecycle, m.verification, m.freshness, '
        '       m.type, m.pinned, m.critical, COALESCE(m.recall_count,0), '
        '       m.updated_at, '
        '       EXISTS(SELECT 1 FROM tombstone t WHERE '
        '              t.claim_fingerprint=m.claim_fingerprint '
        '              AND t.overridden_by IS NULL '
        "              AND (t.scope = 'global' OR t.scope = m.project_id "
        "                   OR t.scope = 'private:' || m.project_id || ':' || m.owner_agent_id)) AS tomb, "
        '       v.content '
        'FROM memory m '
        'JOIN memory_version v ON v.id=m.current_version_id AND v.memory_id=m.id '
        'WHERE ' + ' AND '.join(where) + ' '
        'ORDER BY datetime(m.updated_at) DESC, m.id ASC LIMIT ? OFFSET ?',
        params + [limit, offset],
    ).fetchall()
    return [
        {'id': r[0], 'scope': r[1], 'lifecycle': r[2],
         'verification': r[3], 'freshness': r[4], 'type': r[5],
         'pinned': bool(r[6]), 'critical': bool(r[7]),
         'recall_count': r[8], 'updated_at': r[9],
         'tombstoned': bool(r[10]), 'content': r[11]}
        for r in rows
    ]


def get_memory_detail(conn, project_id, agent_id, memory_id):
    """Full governed record for one memory: labels, provenance, version chain,
    tombstones, triples and linked decisions. None if absent or not accessible.

    Private memories owned by another agent return None, not an error, so the
    caller cannot use this path to probe for existence.
    """
    if _membership_role(conn, project_id, agent_id) is None:
        return None
    m = conn.execute(
        'SELECT id, project_id, scope, owner_agent_id, type, lifecycle, '
        '       verification, freshness, current_version_id, pinned, critical, '
        '       created_at, updated_at, claim_fingerprint, '
        '       COALESCE(recall_count,0), last_recalled '
        'FROM memory WHERE id = ? AND project_id = ?',
        (memory_id, project_id),
    ).fetchone()
    if m is None:
        return None
    if m[2] == 'private' and m[3] != agent_id:
        return None
    has_wtu = 'when_to_use' in _table_cols(conn, 'memory_version')
    wtu_expr = 'when_to_use' if has_wtu else 'NULL'
    v = conn.execute(
        f'SELECT id, content, reason, created_by_agent_id, created_at, '
        f'       validated_at, valid_from, valid_until, supersedes_version_id, '
        f'       source_hash, source_commit, source_file, {wtu_expr} '
        f'FROM memory_version WHERE id = ?', (m[8],)
    ).fetchone()
    versions = conn.execute(
        'SELECT id, valid_from, valid_until, supersedes_version_id, '
        '       created_by_agent_id, LENGTH(content) '
        'FROM memory_version WHERE memory_id = ? '
        'ORDER BY datetime(valid_from) ASC, id ASC', (memory_id,)
    ).fetchall()
    tombstones = conn.execute(
        'SELECT id, scope, reason, created_at FROM tombstone '
        'WHERE claim_fingerprint = ? AND overridden_by IS NULL '
        "  AND (scope = 'global' OR scope = ? OR scope = ?) "
        'ORDER BY created_at DESC',
        (m[13], project_id, f'private:{project_id}:{m[3]}'),
    ).fetchall()
    triples = conn.execute(
        'SELECT subject, predicate, object FROM memory_triple '
        'WHERE memory_id = ? AND version_id = ? ORDER BY id',
        (memory_id, m[8])
    ).fetchall()
    links = []
    if store._table_exists(conn, 'decision_link'):
        links = conn.execute(
            'SELECT dl.decision_id, d.title, d.status, d.lifecycle, dl.relation '
            'FROM decision_link dl JOIN decision d ON d.id = dl.decision_id '
            "WHERE dl.target_type = 'memory' AND dl.target_id = ? "
            'ORDER BY dl.decision_id', (memory_id,)
        ).fetchall()
    topics = []
    if store._table_exists(conn, 'memory_topic'):
        topics = conn.execute(
            'SELECT kt.id FROM memory_topic mt '
            'JOIN knowledge_topic kt ON kt.id = mt.topic_id '
            'WHERE mt.memory_id = ? ORDER BY kt.id', (memory_id,)
        ).fetchall()
    return {
        'memory': {
            'id': m[0], 'project_id': m[1], 'scope': m[2],
            'owner_agent_id': m[3], 'type': m[4], 'lifecycle': m[5],
            'verification': m[6], 'freshness': m[7],
            'current_version_id': m[8], 'pinned': bool(m[9]),
            'critical': bool(m[10]), 'created_at': m[11],
            'updated_at': m[12], 'claim_fingerprint': m[13],
            'recall_count': m[14], 'last_recalled': m[15],
        },
        'version': (None if v is None else {
            'id': v[0], 'content': v[1], 'reason': v[2],
            'created_by_agent_id': v[3], 'created_at': v[4],
            'validated_at': v[5], 'valid_from': v[6],
            'valid_until': v[7], 'supersedes_version_id': v[8],
            'source_hash': v[9], 'source_commit': v[10],
            'source_file': v[11], 'when_to_use': v[12],
        }),
        'versions': [
            {'id': r[0], 'valid_from': r[1], 'valid_until': r[2],
             'supersedes_version_id': r[3], 'created_by_agent_id': r[4],
             'content_chars': r[5]}
            for r in versions
        ],
        'tombstones': [
            {'id': r[0], 'scope': r[1], 'reason': r[2], 'created_at': r[3]}
            for r in tombstones
        ],
        'triples': [
            {'subject': r[0], 'predicate': r[1], 'object': r[2]}
            for r in triples
        ],
        'topics': [r[0] for r in topics],
        'decisions': [
            {'id': r[0], 'title': r[1], 'status': r[2],
             'lifecycle': r[3], 'relation': r[4]}
            for r in links
        ],
    }

