<h1 align="center">🧠 MemCore</h1>

<p align="center">
  <strong>Governed, bitemporal, local-first memory engine for AI coding agents</strong>
</p>

<p align="center">
  <a href="https://pypi.org/project/memcore-omnix/"><img src="https://img.shields.io/pypi/v/memcore-omnix?style=flat-square&color=blue" alt="PyPI" /></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10+-blue?style=flat-square" alt="Python 3.10+" /></a>
  <a href="#how-it-works"><img src="https://img.shields.io/badge/engine-SQLite_WAL_+_FTS5-07405E?style=flat-square" alt="SQLite WAL and FTS5" /></a>
  <a href="#how-it-works"><img src="https://img.shields.io/badge/runtime-Zero_Daemons_%7C_0_Ports-10b981?style=flat-square" alt="Zero Daemons" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-slate?style=flat-square" alt="MIT License" /></a>
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#why-memcore">Why MemCore</a> ·
  <a href="#how-it-works">How It Works</a> ·
  <a href="#cli-reference">CLI</a> ·
  <a href="#mcp-and-hermes">MCP (30 Tools · 18 by Default) &amp; Hermes</a> ·
  <a href="#verification">Verification</a>
</p>

<p align="center">
  <img src="assets/before-after.svg" width="100%" alt="MemCore — Ungoverned Vector Search vs MemCore Bitemporal Governance" />
</p>

Flat agent memory stores dump raw conversational text into append-only files or vector databases—over time triggering stale instructions, contradictory guesses, and prompt bloat. **MemCore** replaces uncurated recall with bitemporal versioning, cryptographic tombstone vetoes, file-anchored gotchas, and progressive L0/L1/L2 retrieval **100% locally in-process** (Python stdlib + SQLite WAL + FTS5 + PyYAML; zero embedding models, zero background daemons, zero open ports).

---

<a id="why-memcore"></a>
## Why MemCore

| Challenge | Ungoverned Memory Store | MemCore Architecture |
| :--- | :--- | :--- |
| **Contradictory Facts** | Returns conflicting old and new claims together. | **Bitemporal Superseding (`superseded`)**: immutable version chains with explicit `valid_from` / `valid_until`. |
| **Disproven Claims** | Re-learns rejected errors across sessions. | **Tombstone Registry (`tombstone`)**: cryptographic claim fingerprints enforce permanent refusal barriers. |
| **Context Bloat** | Injects full prose paragraphs every turn. | **Progressive Retrieval (L0 / L1 / L2)**: compact `#mID [scope\|lifecycle]` headlines, expanding on demand. |
| **Opaque Storage** | Trapped in binary blobs or external SaaS. | **Markdown Vault Mirror + Disposable Rebuild**: human-readable `.md` vault with `memcore rebuild` recovery. |
| **Repeated Debugging Loops** | Retries failing fixes blindly. | **Tripwires & File Gotchas**: arms failure patterns (`tripwire`) and surfaces file-scoped hazards (`gotchas`). |
| **Prompt Poisoning** | Web scrapes auto-promote untrusted claims. | **Tainted Context Guard**: forces untrusted external I/O into `candidate` quarantine instead of `accepted`. |
| **Bilingual Recall** | Plain BM25 misses glued Thai/CJK terms. | **Reciprocal Rank Fusion ($k=60$)**: combines SQLite FTS5 BM25 with normalized Unicode/alias substring matching. |
| **Procedural Promotion** | High-recall workflows remain buried in notes. | **Skill Graduation Pipeline (`graduate`)**: exports `skill-proof.candidate.v1` JSONL or links to existing skills. |
| **Domain Organization** | Facts accumulate without structure or trade tracking. | **Knowledge Topics & Trading Pack**: hierarchical `topic` slugs plus structured thesis → trade → review logs. |

---

<a id="how-it-works"></a>
## How It Works

```text
  Human & Git Layer: Markdown Vault (~/.memcore/vault/)
  ├── profile.md, wiki/*.md, decisions/*.md, dream-reports/*.md, tombstones.md
                         ▲        │
         vault export / sync    rebuild
                         │        ▼
  In-Process Engine: SQLite WAL + FTS5 (~/.memcore/memory.db)
  ├── Governance    : [scope | lifecycle | verification | freshness] + tombstones
  ├── Lexical RRF   : FTS5 BM25 + Unicode/CJK/Thai substring lane (zero models)
  ├── Anti-Loop     : tripwire registry, file gotchas, sleep metabolism, compact
  └── Graduation    : memcore graduate export (skill-proof.candidate.v1 JSONL)
                         │
                         ▼
     30-Tool stdio MCP Server / CLI / Optional Hermes Provider
```

### Epistemic Dimensions & Progressive Context

Every memory carries four explicit axes:

```text
[scope | lifecycle | verification | freshness]
```

- **`scope`**: `private` (agent-isolated) or `project` (shared within project membership)
- **`lifecycle`**: `candidate`, `accepted`, `conflict`, `superseded`, `rejected`, or `disabled`
- **`verification`**: `user_authoritative`, `source_backed` (file path + SHA-256 staleness tracking), `runtime_verified`, or `unverified`
- **`freshness`**: time/reinforcement decay transitioning through `current`, `aging`, and `stale`

Progressive retrieval keeps turns compact by injecting only the **L0 index** until the model requests **L1** (`memory_search`) or **L2** (`memory_get` / `memcore show`):

```text
Shared project memory (memcore):
- #mem-7a1c [project|accepted] API server requires Python 3.10+ and SQLite WAL mode.
- #dec-04b2 [project|accepted] Architecture Decision: validate timestamps strictly as ISO-8601.
```

---

<a id="quick-start"></a>
## Quick Start (Standalone)

MemCore resolves the caller identity automatically when a single agent or project member exists (`implicit_agent_id`), or via `MEMCORE_AGENT` / `--agent`:

```bash
pip install memcore-omnix

# Initialize store, backups, bindings, and register the 30-tool MCP server across detected clients
memcore install

# Check SQLite integrity, FTS5 sync (memory/decision/tripwire), provenance seals, and backups
memcore doctor --json
memcore pulse --project default

# Store and search memories immediately
memcore remember "Always validate API timestamps as ISO-8601 UTC." --project default --type decision
memcore search "timestamp validation" --project default
```

---

<a id="cli-reference"></a>
## CLI Reference

### Core Memory, Topics & Progressive Reads

```bash
memcore pulse --project default
memcore list --project default --lifecycle accepted --limit 20 --json
memcore show mem-abc123
memcore read mem-abc123 --level outline            # Metadata/structure without body prose
memcore supersede mem-abc123 "New fact" --reason "Updated invariant"
memcore reject mem-abc123 "Disproven by production trace"
memcore topic create ai/agents --title "Agent Architecture"
```

### Vault, Recovery, Git Project Sync & Compaction

```bash
memcore backup                                     # Snapshot DB to recovery point
memcore vault export --path ~/.memcore/vault
memcore vault sync --path ~/.memcore/vault
memcore rebuild --path ~/.memcore/vault            # Reconstruct SQLite DB from Markdown vault
memcore export-project --project default --output project.memcore.jsonl
memcore import-project project.memcore.jsonl --project default
memcore compact --project default --older-than 14 --dry-run
memcore sleep --vault ~/.memcore/vault --project default
```

### Tripwires, Gotchas & Closed-Loop Skill Graduation

```bash
memcore tripwire arm --project default --error "OperationalError: database is locked" --failed "Used DEFERRED tx" --file "store.py"
memcore tripwire check --project default --query "database is locked"
memcore gotchas store.py --json

# Review high-recall memories, export Contract 1 JSONL, or pipe directly to Skill Proof
memcore graduate list --project default --include-content
memcore graduate export --project default | skill-proof crystallize --from-candidates - --dry-run --json
memcore graduate apply <memory-id> --slug <skill-slug> --project default
memcore graduate dismiss <memory-id> --reason "static hardware fact" --project default
```

---

<a id="mcp-and-hermes"></a>
## MCP Server (30 Tools, 18 Advertised by Default) & Optional Hermes Integration

`memcore install` registers the stdio JSON-RPC server (`memcore mcp` / `memcore-mcp`) across Claude Code, Codex CLI, Gemini CLI, Antigravity, Cursor, Windsurf, VS Code, OpenCode, and Cline.

**Surface gate:** tools whose backing tables have never held a row in a real store — knowledge topics, triples, tripwires and the trading pack — are not advertised by default, so an agent reads 18 schemas instead of 30. Nothing is removed: set `MEMCORE_MCP_SURFACE=full` to advertise all 30, and a call to a dormant tool answers with that hint.

| Category | MCP Tools |
| :--- | :--- |
| **Core Memory (12)** | `memory_remember`, `memory_search`, `memory_list`, `memory_get`, `memory_promote`, `memory_supersede`, `memory_reject`, `memory_feedback`, `memory_review_queue`, `memory_review_decide`, `memory_triple_query`, `memory_status` |
| **Health & Maintenance (4)** | `memory_doctor`, `memory_contradictions`, `memory_decay`, `memory_backup` |
| **Hazards & Tripwires (4)** | `memory_gotchas`, `memory_tripwire_check`, `memory_tripwire_arm`, `memory_tripwire_disarm` |
| **Skill Graduation (2)** | `memory_graduation_candidates`, `memory_graduate` |
| **Knowledge Topics (5)** | `topic_create`, `topic_list`, `topic_show`, `topic_update`, `topic_delete` |
| **Trading Pack (3)** | `trading_thesis`, `trading_trade`, `trading_review` |

### MCP Process Identity, Scope & Recall Telemetry

- **Identity & Store Pinning:** The MCP server takes its identity from `MEMCORE_AGENT` when set, otherwise resolves the store's unambiguous agent (`store.implicit_agent_id`) and fails clearly if ambiguous. `MEMCORE_DB_PATH` pins the database path. Caller tool arguments cannot spoof server identity or redirect the DB; project authorization checks actual `project_membership`.
- **Optional Environment Customization:** `MEMCORE_ALIASES_FILE` overlays custom bilingual/domain search aliases externally without modifying source code.
- **Recall Telemetry:** Completed recall calls log query SHA-256 digests and character lengths (not raw query text) to `usage.jsonl` **beside the store being queried** (`$MEMCORE_DATA_DIR/usage.jsonl` overrides; an in-memory store logs nothing), so a scratch store never writes into another store's telemetry. Because plain hashes do not anonymize low-entropy queries against guessing, protect `usage.jsonl` alongside sensitive local data.

### Optional Native Hermes Provider

```yaml
# ~/.hermes/config.yaml
memory:
  provider: memcore

plugins:
  entries:
    memcore:
      settings:
        store_path: ~/.memcore/memory.db
        default_project: default
        agent_name: hermes
        auto_join: true
        auto_curate: true
        inject:
          budget_chars: 1200
          max_items: 8
          compact_index: true
```

Deploy or verify the tracked Hermes plugin copy anytime with:

```bash
python scripts/deploy_hermes_plugin.py --check
```

---

## Standalone or Ecosystem

MemCore runs 100% standalone, or connects via explicit files/pipes with its zero-daemon companions:

| Pillar | Hub | Role |
| :--- | :--- | :--- |
| **[trimtok](https://github.com/Stxyu-p/trimtok)** | `~/.trimtok` | In-process context shield, `#ref` CCR vault & `[tt:...]` write-safety guard |
| **[MemCore](https://github.com/Stxyu-p/memcore)** | `~/.memcore` | Bitemporal governed memory with SQLite FTS5 & graduation export |
| **[Skill Proof](https://github.com/Stxyu-p/skill-proof)** | `~/.agents/skills` | Zero-dependency skill router, canonical vault & SOP gatekeeper |

```bash
pip install trimtok memcore-omnix skill-proof-router
trimtok install && memcore install && skill-proof install
```

---

<a id="verification"></a>
## Verification

```bash
python -m unittest discover -s tests
python -m unittest discover -s harness
```

---

## License

MIT — see [LICENSE](LICENSE).
