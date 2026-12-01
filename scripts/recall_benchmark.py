"""Recall ranking benchmark on a COPY of the live store (read-only, no live writes).

Run from the repo root:  python scripts/recall_benchmark.py

Prints, per probe query, the rank of the memory that *should* answer it. Use it
before/after touching recall ranking (lane weights, coverage, decay) — the two
Thai probes were rank 6 and rank 4 before the query-coverage term landed.
"""
import os, sys, sqlite3, shutil, tempfile, pathlib

SCRATCH = pathlib.Path(os.environ.get("TMPDIR", tempfile.gettempdir())) / "memcore_diag"
SCRATCH.mkdir(parents=True, exist_ok=True)
copy = SCRATCH / "memory.db"
live = pathlib.Path.home() / ".memcore" / "memory.db"
src = sqlite3.connect(f"file:{live}?mode=ro", uri=True)
dst = sqlite3.connect(copy)
src.backup(dst)
src.close(); dst.close()
os.environ["MEMCORE_DB_PATH"] = str(copy)
os.environ["MEMCORE_DATA_DIR"] = str(SCRATCH)

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from memcore import store, recall
from memcore.cli_support import _resolve_project_ref, _agent_identity_or_exit

conn = store.open_store(str(copy))
pid, err = _resolve_project_ref(conn, "default")
assert pid, err
aid, _created = _agent_identity_or_exit(conn, "hermes")


cases = {
    "เด็ค 6650": "mem-e1ea3ab0de5c",
    "ไฟกะเช้า": "mem-acfa9333f7a2",
    "โลตัส สายไหม": "mem-032bc7bb394b",
    "trimtok": "mem-e515266c8f45",
    "hermes plugin deploy": "mem-58d4e72205eb",
    "backup": None,
}

for q, expect in cases.items():
    rows = recall.search(conn, pid, aid, q, limit=20)
    ids = [r[0] for r in rows]
    pos = ids.index(expect) + 1 if expect and expect in ids else None
    print(f"\n=== {q!r}  -> {len(ids)} rows  expected={expect} pos={pos}")
    for i, r in enumerate(rows[:5], 1):
        print(f"  {i}. {r[0]} rank={r[7]:.3f} {str(r[5])[:64]!r}")
