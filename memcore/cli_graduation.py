"""MemCore CLI — `graduate` subcommands for MemCore -> Skill Proof graduation."""
from __future__ import annotations

import pathlib
import sys

from . import graduation
from .cli_support import _agent_identity_or_exit, _open, _open_readonly, _out, _project_or_exit


def cmd_graduate_list(args) -> None:
    conn = _open_readonly(args)
    try:
        pid = _project_or_exit(conn, args.project) if getattr(args, "project", None) else None
        limit = int(getattr(args, "limit", 50) or 50)
        cands = graduation.list_graduation_candidates(
            conn,
            project_id=pid,
            min_recalls=int(getattr(args, "min_recalls", 5) or 5),
            include_content=bool(getattr(args, "include_content", False)),
            include_handled=bool(getattr(args, "include_handled", False)),
        )[:limit]
        if getattr(args, "json", False):
            _out({"project_id": pid, "count": len(cands), "candidates": cands})
        else:
            if not cands:
                print("no skill graduation candidates found")
            for c in cands:
                flags = " ".join(
                    f for f, v in (("pinned", c["pinned"]), ("critical", c["critical"])) if v
                )
                suffix = f" [{flags}]" if flags else ""
                print(f"{c['id']}  recalls={c['recall_count']}  type={c['type']}{suffix}")
                if c.get("content"):
                    print(f"  {c['content'].splitlines()[0][:120]}")
    finally:
        conn.close()


def cmd_graduate_draft(args) -> None:
    conn = _open_readonly(args)
    try:
        pid = _project_or_exit(conn, args.project) if getattr(args, "project", None) else None
        draft = graduation.draft_graduation_candidate(
            conn,
            args.memory_id,
            project_id=pid,
            slug=getattr(args, "slug", None),
            category=getattr(args, "category", None),
        )
        if getattr(args, "json", False) or True:
            _out(draft)
    finally:
        conn.close()


def cmd_graduate_export(args) -> None:
    conn = _open_readonly(args)
    try:
        pid = _project_or_exit(conn, args.project) if getattr(args, "project", None) else None
        ids_raw = getattr(args, "ids", None)
        mem_ids = [s.strip() for s in str(ids_raw).split(",") if s.strip()] if ids_raw else None
        jsonl = graduation.export_candidates_jsonl(
            conn,
            project_id=pid,
            memory_ids=mem_ids,
            min_recalls=int(getattr(args, "min_recalls", 5) or 5),
        )
        out_path = getattr(args, "output", None)
        if out_path:
            p = pathlib.Path(out_path).expanduser()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(jsonl, encoding="utf-8")
            print(f"exported graduation candidates to {p}")
        else:
            sys.stdout.write(jsonl)
    finally:
        conn.close()


def cmd_graduate_apply(args) -> None:
    conn = _open(args)
    try:
        pid = _project_or_exit(conn, args.project)
        aid, exists = _agent_identity_or_exit(conn, getattr(args, "agent", None))
        if not exists:
            sys.exit(f"error: agent {aid} does not exist; create it first")
        res = graduation.record_graduation(
            conn,
            pid,
            aid,
            args.memory_id,
            skill_slug=args.slug,
            skill_path=getattr(args, "skill_path", None),
            reason=getattr(args, "reason", None),
        )
        _out(res)
    finally:
        conn.close()


def cmd_graduate_dismiss(args) -> None:
    conn = _open(args)
    try:
        pid = _project_or_exit(conn, args.project)
        aid, exists = _agent_identity_or_exit(conn, getattr(args, "agent", None))
        if not exists:
            sys.exit(f"error: agent {aid} does not exist; create it first")
        res = graduation.dismiss_graduation(
            conn,
            pid,
            aid,
            args.memory_id,
            reason=args.reason,
        )
        _out(res)
    finally:
        conn.close()
