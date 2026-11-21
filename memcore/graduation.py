"""MemCore — governed skill-graduation lifecycle (MemCore -> skill-proof.candidate.v1)."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

from . import doctor, store
from .write_governance import _require_membership
from .write_support import MemCoreError, NotFound, _audit, _now, _table_cols

SKILL_GRADUATION_DDL = """
CREATE TABLE IF NOT EXISTS skill_graduation (
    memory_id       TEXT PRIMARY KEY REFERENCES memory(id),
    project_id      TEXT NOT NULL REFERENCES project(id),
    status          TEXT NOT NULL CHECK (status IN ('drafted','graduated','dismissed')),
    skill_slug      TEXT,
    skill_path      TEXT,
    reason          TEXT,
    actor_agent_id  TEXT REFERENCES agent(id),
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_skill_graduation_project ON skill_graduation(project_id, status);
"""

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_CMD_BACKTICK_RE = re.compile(r"`([^`\n]{3,120})`")
_PITFALL_RE = re.compile(r"(?i)\b(?:never|do not|don't|avoid|must not|warning|pitfall)\b|ห้าม|อย่า")


def ensure_skill_graduation_table(conn: sqlite3.Connection) -> bool:
    """Create the additive ``skill_graduation`` table lazily on write paths only."""
    if store._table_exists(conn, "skill_graduation"):
        return False
    with store.write_tx(conn):
        if not store._table_exists(conn, "skill_graduation"):
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS skill_graduation (
                    memory_id       TEXT PRIMARY KEY REFERENCES memory(id),
                    project_id      TEXT NOT NULL REFERENCES project(id),
                    status          TEXT NOT NULL CHECK (status IN ('drafted','graduated','dismissed')),
                    skill_slug      TEXT,
                    skill_path      TEXT,
                    reason          TEXT,
                    actor_agent_id  TEXT REFERENCES agent(id),
                    updated_at      TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_skill_graduation_project "
                "ON skill_graduation(project_id, status)"
            )
            return True
    return False


def _derive_slug(memory_id: str, content: str, when_to_use: str | None = None) -> str:
    head = (content or "").splitlines()[0] if content else ""
    prefix = head.split(":", 1)[0] if ":" in head[:60] else head
    raw = re.sub(r"^[#*`\s\-\[\]]+", "", prefix).strip().lower()
    slug = _SLUG_CLEAN_RE.sub("-", raw).strip("-")[:48].strip("-")
    if len(slug) < 3 and when_to_use:
        slug = _SLUG_CLEAN_RE.sub("-", when_to_use.lower()).strip("-")[:48].strip("-")
    if len(slug) < 3:
        tail = re.sub(r"[^a-z0-9]+", "", str(memory_id).lower())[-8:] or "skill"
        slug = f"mem-{tail}"
    return slug


def _extract_structure(content: str) -> tuple[str, list[str], list[str], str | None]:
    lines = [line.strip() for line in (content or "").splitlines() if line.strip()]
    first = lines[0] if lines else "Graduated procedural workflow"
    clean_first = re.sub(r"^[#*`\-\s]+", "", first).strip()
    description = clean_first[:120] if len(clean_first) <= 120 else clean_first[:117].rstrip() + "..."

    steps: list[str] = []
    pitfalls: list[str] = []
    for line in lines:
        stripped = re.sub(r"^(?:[-*+]|\d+[.)])\s*", "", line).strip()
        if not stripped:
            continue
        if _PITFALL_RE.search(stripped):
            if stripped not in pitfalls:
                pitfalls.append(stripped)
        elif line != first or len(lines) == 1:
            if stripped not in steps:
                steps.append(stripped)
    if not steps:
        steps = [clean_first]

    verification_cmd: str | None = None
    for m in _CMD_BACKTICK_RE.finditer(content or ""):
        cand = m.group(1).strip()
        if any(ch in cand for ch in (" ", "-", "/")) and not cand.startswith(("http://", "https://")):
            verification_cmd = cand
            break
    return description, steps[:12], pitfalls[:8], verification_cmd


def list_graduation_candidates(
    conn: sqlite3.Connection,
    project_id: str | None = None,
    min_recalls: int = doctor.SKILL_GRADUATION_MIN_RECALLS,
    include_content: bool = False,
    include_handled: bool = False,
) -> list[dict[str, Any]]:
    """Return project memories eligible to graduate into reusable skills."""
    return doctor.skill_graduation_candidates(
        conn,
        project_id=project_id,
        min_recalls=min_recalls,
        include_content=include_content,
        include_handled=include_handled,
    )


def draft_graduation_candidate(
    conn: sqlite3.Connection,
    memory_id: str,
    *,
    project_id: str | None = None,
    slug: str | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """Build a standalone ``skill-proof.candidate.v1`` record for one memory."""
    has_wtu = "when_to_use" in _table_cols(conn, "memory_version")
    wtu_col = "v.when_to_use" if has_wtu else "NULL"
    sql = (
        f"SELECT m.id, m.project_id, m.type, v.content, {wtu_col}, v.source_file "
        "FROM memory m "
        "JOIN memory_version v ON v.id = m.current_version_id AND v.memory_id = m.id "
        "WHERE m.id = ?"
    )
    params: list[Any] = [memory_id]
    if project_id:
        sql += " AND m.project_id = ?"
        params.append(project_id)
    row = conn.execute(sql, tuple(params)).fetchone()
    if row is None:
        raise NotFound(f"memory not found: {memory_id}")

    mid, pid, mtype, content, wtu, source_file = row
    ev_rows = conn.execute(
        "SELECT e.id, e.source_uri, e.source_label "
        "FROM evidence_link el "
        "JOIN evidence e ON e.id = el.evidence_id "
        "JOIN memory m ON m.current_version_id = el.memory_version_id "
        "WHERE m.id = ? ORDER BY e.captured_at ASC",
        (mid,),
    ).fetchall()

    resolved_category = str(category or "").strip()
    if not resolved_category and store._table_exists(conn, "memory_topic"):
        trow = conn.execute(
            "SELECT topic_id FROM memory_topic WHERE memory_id = ? ORDER BY topic_id ASC LIMIT 1",
            (mid,),
        ).fetchone()
        if trow and trow[0]:
            resolved_category = str(trow[0]).split("/", 1)[0]
    if not resolved_category:
        resolved_category = "devops" if mtype in ("fact", "decision") else str(mtype or "devops")

    resolved_slug = _derive_slug(mid, slug or content, wtu) if not slug else _SLUG_CLEAN_RE.sub("-", slug.lower()).strip("-")
    if not resolved_slug:
        resolved_slug = _derive_slug(mid, content, wtu)

    description, steps, pitfalls, verification_cmd = _extract_structure(content or "")
    evidence_refs: list[str] = [mid]
    if source_file:
        evidence_refs.append(str(source_file))
    for eid, uri, label in ev_rows:
        ref = str(uri or label or eid)
        if ref and ref not in evidence_refs:
            evidence_refs.append(ref)

    prov_sha = hashlib.sha256((content or "").encode("utf-8")).hexdigest()
    return {
        "schema": "skill-proof.candidate.v1",
        "slug": resolved_slug,
        "name": resolved_slug,
        "description": description,
        "category": resolved_category,
        "when_to_use": (str(wtu).strip() if wtu else f"Use when handling tasks related to {resolved_slug.replace('-', ' ')}."),
        "steps": steps,
        "pitfalls": pitfalls,
        "verification_cmd": verification_cmd,
        "evidence_refs": evidence_refs,
        "provenance_sha256": prov_sha,
        "source_tool": "memcore",
    }


def export_candidates_jsonl(
    conn: sqlite3.Connection,
    project_id: str | None = None,
    memory_ids: list[str] | tuple[str, ...] | None = None,
    min_recalls: int = doctor.SKILL_GRADUATION_MIN_RECALLS,
) -> str:
    """Export unhandled graduation candidates (or explicit *memory_ids*) as Contract 1 JSONL."""
    if memory_ids:
        target_ids = [str(mid).strip() for mid in memory_ids if str(mid).strip()]
    else:
        cands = list_graduation_candidates(
            conn,
            project_id=project_id,
            min_recalls=min_recalls,
            include_content=False,
            include_handled=False,
        )
        target_ids = [c["id"] for c in cands]

    lines: list[str] = []
    for mid in target_ids:
        draft = draft_graduation_candidate(conn, mid, project_id=project_id)
        lines.append(json.dumps(draft, ensure_ascii=False))
    return ("\n".join(lines) + "\n") if lines else ""


def _upsert_graduation_state(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    agent_id: str,
    memory_id: str,
    status: str,
    skill_slug: str | None = None,
    skill_path: str | None = None,
    reason: str | None = None,
    audit_action: str,
) -> dict[str, Any]:
    _require_membership(conn, project_id, agent_id)
    row = conn.execute(
        "SELECT id, project_id FROM memory WHERE id = ?",
        (memory_id,),
    ).fetchone()
    if row is None or row[1] != project_id:
        raise NotFound(f"memory {memory_id} not found in project {project_id}")

    ensure_skill_graduation_table(conn)
    now = _now()
    with store.write_tx(conn):
        conn.execute(
            """
            INSERT INTO skill_graduation (
                memory_id, project_id, status, skill_slug, skill_path, reason, actor_agent_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(memory_id) DO UPDATE SET
                status = excluded.status,
                skill_slug = COALESCE(excluded.skill_slug, skill_graduation.skill_slug),
                skill_path = COALESCE(excluded.skill_path, skill_graduation.skill_path),
                reason = COALESCE(excluded.reason, skill_graduation.reason),
                actor_agent_id = excluded.actor_agent_id,
                updated_at = excluded.updated_at
            """,
            (memory_id, project_id, status, skill_slug, skill_path, reason, agent_id, now),
        )
        _audit(
            conn,
            audit_action,
            agent_id,
            memory_id,
            project_id,
            {
                "status": status,
                "skill_slug": skill_slug,
                "skill_path": skill_path,
                "reason": reason,
            },
        )
    return {
        "memory_id": memory_id,
        "project_id": project_id,
        "status": status,
        "skill_slug": skill_slug,
        "skill_path": skill_path,
        "reason": reason,
        "updated_at": now,
    }


def record_graduation(
    conn: sqlite3.Connection,
    project_id: str,
    agent_id: str,
    memory_id: str,
    *,
    skill_slug: str,
    skill_path: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Mark *memory_id* as graduated into a skill so it leaves the active queue."""
    slug = str(skill_slug or "").strip()
    if not slug:
        raise MemCoreError("skill_slug is required to record graduation")
    return _upsert_graduation_state(
        conn,
        project_id=project_id,
        agent_id=agent_id,
        memory_id=memory_id,
        status="graduated",
        skill_slug=slug,
        skill_path=skill_path,
        reason=reason,
        audit_action="skill_graduated",
    )


def dismiss_graduation(
    conn: sqlite3.Connection,
    project_id: str,
    agent_id: str,
    memory_id: str,
    *,
    reason: str,
) -> dict[str, Any]:
    """Dismiss *memory_id* from graduation (e.g. non-procedural static fact)."""
    clean_reason = str(reason or "").strip()
    if not clean_reason:
        raise MemCoreError("reason is required to dismiss graduation candidate")
    return _upsert_graduation_state(
        conn,
        project_id=project_id,
        agent_id=agent_id,
        memory_id=memory_id,
        status="dismissed",
        reason=clean_reason,
        audit_action="skill_graduation_dismissed",
    )
