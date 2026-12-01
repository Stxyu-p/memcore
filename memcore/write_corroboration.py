"""MemCore writes — acceptance policy for the autonomy lanes.

Only the accept half lives here: one deep promotion step (conflict gate ->
hold -> accept) shared by the explicit-durable, semantic and feedback lanes.
Corroboration counting and the Golden Rule crown were removed: they required
3 / 5 distinct agents writing the same claim, which a single-agent store can
never reach, so the lane could not fire by construction.
"""
from . import store

from .write_governance import (
    _current_claim_identity,
    _require_memory_write_access,
    _tombstone_active,
    pre_accept_conflict_check,
)

from .write_support import (
    MemCoreError,
    NotFound,
    TombstoneBlocked,
    _audit,
    _now,
    fingerprint,
)


#: Semantic confidence at or above which a `remember` verdict self-accepts.
HIGH_CONFIDENCE_ACCEPT = 0.95


def accept_memory(conn, memory_id, agent_id, reason, _manage_transaction=True):
    """Promote a memory candidate/conflict -> accepted. Audited. Reversible.

    Used by the autonomy paths (explicit durable signals, high-confidence
    semantic verdicts, feedback). Human-equivalent trust: verification is left
    untouched here — callers set it explicitly. Terminal lifecycles refuse; the
    tombstone veto is checked BEFORE the already-accepted early return, so
    re-accepting a row whose fingerprint was tombstoned elsewhere still refuses
    loudly instead of silently succeeding.
    """
    with store.write_tx(conn, manage=_manage_transaction):
        project_id, scope, owner, lifecycle, _role = _require_memory_write_access(
            conn, memory_id, agent_id
        )
        if lifecycle in ('rejected', 'disabled', 'superseded'):
            raise MemCoreError(
                f'cannot accept terminal memory (lifecycle={lifecycle})'
            )
        _cur_ver, claim_fp = _current_claim_identity(conn, memory_id)
        blocked = _tombstone_active(
            conn, claim_fp, project_id, scope=scope, agent_id=owner
        )
        if blocked:
            raise TombstoneBlocked(claim_fp, blocked[0])
        if lifecycle == 'accepted':
            return False
        conn.execute(
            "UPDATE memory SET lifecycle='accepted', updated_at=? WHERE id=?",
            (_now(), memory_id),
        )
        _audit(conn, 'auto_accept', agent_id, memory_id, project_id,
               {'reason': reason, 'previous_lifecycle': lifecycle})
    return True


def auto_accept(conn, memory_id, agent_id, reason):
    """One deep promotion step: conflict gate -> hold -> accept.

    Owns the whole auto-accept sequence every promotion lane used to
    re-assemble by hand: fetch the live row, run pre_accept_conflict_check,
    audit-only hold on hits (never resolve, never touch the opposing row),
    accept_memory on clean. Joins the caller's already-open transaction: no
    BEGIN/COMMIT here, so a missing transaction is a caller bug, not this
    function's to mask.
    Returns {'held': bool, 'hits': [...], 'accepted': bool,
    'transitioned': bool}.
    """
    row = conn.execute(
        'SELECT m.project_id, v.content, m.claim_fingerprint '
        'FROM memory m JOIN memory_version v '
        'ON v.id = m.current_version_id AND v.memory_id = m.id '
        'WHERE m.id=?',
        (memory_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f'memory {memory_id} not found')
    project_id, content, claim_fp = row
    if not claim_fp:
        # Legacy rows predate the stored fingerprint; the lanes always swept
        # on the content-derived print, so fall back to it (accept_memory
        # repairs the stored NULL when it runs).
        claim_fp = fingerprint(content)
    hits = pre_accept_conflict_check(
        conn, project_id, content, exclude_memory_id=memory_id)
    if hits:
        _audit(conn, 'contradiction-hold', agent_id, memory_id, project_id,
               {'hits': [list(h) for h in hits]})
        return {'held': True, 'hits': hits, 'accepted': False,
                'transitioned': False}
    transitioned = accept_memory(
        conn, memory_id, agent_id, reason, _manage_transaction=False)
    return {'held': False, 'hits': [], 'accepted': True,
            'transitioned': transitioned}
