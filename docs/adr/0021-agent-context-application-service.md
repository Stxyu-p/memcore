# ADR-0021: Agent Context and Application Service Boundary

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decision owners:** MemCore maintainers
- **Related:** ADR-0003 (agent identity/config binding), ADR-0018 (corroboration), ADR-0019 (auto-accept entry points)

## Context

MemCore currently exposes several ways to reach governed memory: Python-level core/client functions, CLI commands, the stdio MCP server, and the optional Hermes integration. These entry points do not all share one application-level contract.

This creates avoidable integration drift:

- An adapter can resolve agent, project, or store configuration differently from another adapter.
- An adapter may call lower-level core or SQLite functions directly and reimplement validation, retrieval formatting, or governance decisions.
- HARK currently has more than one MemCore CLI bridge. Its memory adapter does not consistently pass an explicit agent identity or configured store path, and its recall cache is not keyed by the full execution identity.
- Hermes-specific configuration must remain inside the Hermes adapter. Generic MCP and core code must not infer identity or project defaults by reading Hermes configuration.
- A shared SQLite file on one host is not equivalent to a multi-host memory service. SQLite WAL remains a single-host storage mode.

The objective is not to replace the existing storage engine or governance model. It is to make every integration use the same application semantics while preserving local-first operation and backward compatibility.

## Decision

Introduce two explicit boundaries:

1. **AgentContext** — an immutable, trusted description of the caller and its authorized memory scope for one operation.
2. **MemCore Application Service** — the application use cases that accept an AgentContext and own orchestration across domain logic and storage.

Adapters (CLI, MCP, Python SDK, Hermes, HARK, and future integrations) translate their host-specific configuration into an AgentContext and call the Application Service. Adapters must not independently implement governance, retrieval ranking, authorization, or persistence workflows.

The existing SQLite WAL + FTS5 engine, schema, lifecycle model, bitemporal history, tombstones, provenance, and local-first defaults remain unchanged in this RFC.

## Proposed contract

The following is a conceptual Python contract, not an implementation commitment to these exact module paths:

```python
from dataclasses import dataclass
from typing import Protocol

@dataclass(frozen=True)
class AgentContext:
    # Stable MemCore identity, resolved by a trusted adapter/host.
    agent_id: str
    # Host profile identity; diagnostic/routing metadata, not an authorization grant.
    profile_id: str | None
    # Resolved canonical project identifier, not an ambiguous display name.
    project_id: str
    # Optional host context; never used as authority by itself.
    workspace: str | None = None
    session_id: str | None = None
    # v1 deliberately carries no caller-supplied permission claims.
    # Existing MemCore membership, role, and ownership checks remain authoritative.
    # Opaque identifier for a configured store binding. Do not accept arbitrary
    # filesystem paths from model/tool arguments.
    store_id: str = "default"

@dataclass(frozen=True)
class RememberInput:
    content: str
    memory_type: str = "fact"
    idempotency_key: str | None = None
    source_file: str | None = None
    source_commit: str | None = None
    when_to_use: str | None = None

@dataclass(frozen=True)
class RecallInput:
    query: str
    limit: int = 5
    include_content: bool = True

class MemoryApplication(Protocol):
    def remember(self, context: AgentContext, request: RememberInput): ...
    def recall(self, context: AgentContext, request: RecallInput): ...
    def get(self, context: AgentContext, memory_id: str): ...
    def promote(self, context: AgentContext, memory_id: str): ...
    def supersede(self, context: AgentContext, memory_id: str, content: str, *, reason: str): ...
    def reject(self, context: AgentContext, memory_id: str, *, reason: str): ...
```

The concrete implementation may use existing MemCore result/error types. The important contract is the direction of dependency: trusted context enters at the boundary, application use cases own policy and orchestration, and adapters only translate protocol input/output.

## AgentContext rules

### Identity

- `agent_id` identifies the MemCore actor registered in the store. It must be resolved from trusted host configuration or authenticated credentials.
- `profile_id` distinguishes host profiles when a host supports profiles. It is useful for diagnostics and cache partitioning, but must not silently grant access.
- Do not infer identity from a model-provided tool argument, prompt text, workspace name, or an untrusted environment override.
- An absent or ambiguous identity must fail closed for writes and any operation whose authorization cannot be established. Do not silently fall back to a different agent in a multi-agent store.
- Existing implicit single-agent resolution can remain as a compatibility path at CLI/bootstrap boundaries, but the resolved identity must be explicit by the time an application use case runs.

### Project and workspace

- `project_id` must be canonical and resolved before the service call. Display names/slugs must not be repeatedly resolved in every adapter.
- Workspace/cwd is contextual metadata. It may help a trusted adapter resolve a project binding, but it is not an authorization credential.
- Project membership and private-memory ownership checks remain enforced by MemCore. Context fields do not bypass those checks.

### Authorization and permissions

- AgentContext v1 carries identity and scope, not permission claims. A context object is not an authorization token.
- The Application Service binds the explicit agent/project/store context and delegates authorization to the existing MemCore client/domain checks for project membership, role, and private-memory ownership.
- Do not add a parallel permission engine or trust model-supplied capability strings in this foundation.
- Fine-grained capability tokens (for example `memory:read`, `memory:write`, `memory:govern`) are deferred to a separate design after adapter contracts and policy enforcement points are established.
- Existing governance rules (including candidate/accepted behavior, explicit remember semantics, corroboration, tombstones, and private ownership) remain authoritative. This RFC does not redefine them.

### Store binding

- `store_id` is an opaque configured binding resolved by the host or service. The application layer resolves it to a store implementation.
- Do not expose arbitrary database paths in MCP tool schemas or model-controlled arguments.
- Local default remains `~/.memcore/memory.db`. Hermes may continue to configure a store path through its own plugin settings; HARK and other hosts must resolve the same configured binding when intentionally sharing that store.
- Separate stores remain separate security boundaries. Cache keys and connection pools must include the resolved store identity.

## Application Service responsibilities

The Application Service owns:

1. Structural validation of the trusted AgentContext and explicit binding of agent, project, and store.
2. Authorization enforcement by delegating to the existing MemCore client/domain membership, role, and ownership checks; it must not create a competing policy engine.
3. Use-case orchestration for remember, recall, get, promote, supersede, reject, and feedback.
4. Idempotency and duplicate handling where a use case supports retries.
5. Consistent result and error semantics, while preserving existing MemCore error behavior in the initial facade.
6. Recall orchestration and the single canonical point for governance-aware filtering/ranking.
7. Audit/event emission for mutations and transaction boundaries where the underlying domain operations require them.

It must not own transport concerns such as JSON-RPC framing, MCP protocol negotiation, Hermes hook lifecycle, CLI argument parsing, or HARK voice/session continuity.

## Adapter responsibilities

| Adapter | Responsibilities | Must not do |
|---|---|---|
| Python SDK | Construct/receive trusted context; call application service | Duplicate governance or ranking |
| CLI | Resolve flags/env/default identity and store; call service | Become the canonical policy implementation |
| MCP stdio | Validate protocol envelope, bind trusted server config to context, serialize results | Accept model-selected agent/store identity |
| Hermes plugin/provider | Resolve profile, cwd/path binding, and plugin store settings; invoke service | Implement independent SQLite queries or ranking |
| HARK | Resolve HARK profile/agent/project/store binding; invoke SDK/service | Maintain a second independent MemCore bridge |
| Future remote API | Authenticate caller and resolve context server-side | Trust caller-supplied agent_id/project_id without authorization |

The Hermes-specific `~/.hermes/config.yaml` lookup must not exist in generic core or generic MCP defaults. Generic MCP should use explicit server configuration and documented MemCore defaults only.

## HARK integration implications

HARK should converge on one adapter (prefer the supported Python SDK/application service when dependency compatibility permits; otherwise a single isolated CLI adapter temporarily).

The HARK adapter must:

- Pass the resolved MemCore `agent_id` explicitly for reads and writes.
- Resolve and pass the configured store binding consistently with the Hermes profile when both are intended to share one store.
- Resolve canonical project membership before writes; provisioning must verify both project and membership operations before caching success.
- Key recall caches by at least resolved store identity, agent identity, project identity, normalized query, and result limit. Include any future retrieval-policy/version inputs that can change results.
- Avoid cross-profile cache reuse unless the complete authorization and retrieval context is identical.
- Return a host-neutral no-result response. It must not suggest `ask_hermes` when running in HARK standalone mode.
- Keep short-lived call continuity/session digests in HARK unless an explicit promotion policy says a durable fact should be written to MemCore.

The existing HARK `MemCoreBridge` and `hark_memory.py` CLI path should be consolidated only after behavior parity tests exist. Do not remove either path before tests cover current callers.

## Backward compatibility and migration

1. Add AgentContext and application-service APIs without removing existing public functions.
2. Refactor CLI handlers to call the service while preserving existing command syntax and output where practical.
3. Refactor MCP handlers to bind trusted server configuration to context and call the service; preserve current tool names and schemas unless a separate compatibility review approves changes.
4. Refactor Hermes integration to call the service while retaining its profile/path-binding semantics and native-provider hooks.
5. Migrate HARK to one adapter, with regression tests for profile isolation, custom store paths, project membership, and standalone behavior.
6. Mark direct adapter-to-SQLite access as internal/deprecated before removing it. Do not make a breaking removal in the same change that introduces the service boundary.

## Error semantics

The initial facade preserves existing MemCore exceptions and adds a clear failure for unknown configured store bindings. It does not yet promise a new cross-adapter error-code contract.

A later adapter-conformance step should define stable machine-readable codes for context, identity, project membership, authorization, validation, conflict, storage, and internal failures, then map them at each transport boundary.

Regardless of transport, do not leak stack traces, SQL, filesystem secrets, or other internal details through MCP/tool results. Existing human-readable CLI diagnostics can remain.

## Non-goals

This RFC does not:

- Replace SQLite with PostgreSQL or another database.
- Add a remote server or multi-host consistency guarantees.
- Add mandatory embeddings/vector search.
- Merge HARK continuity/session state into durable memory.
- Change memory lifecycle, corroboration, verification, or tombstone semantics.
- Make all agent integrations identical at the transport/hook level.
- Allow an LLM to choose or impersonate an agent identity.

Remote multi-device access, optional semantic retrieval, and additional storage backends require separate design decisions after this boundary is established.

## Risks and mitigations

| Risk | Mitigation |
|---|---|
| Large refactor changes observable behavior | Introduce service additively; preserve adapters and outputs; migrate one adapter at a time |
| Incorrect identity binding leaks private memory | Fail closed; enforce ownership/membership in service/domain layer; add adversarial isolation tests |
| Context becomes a bag of untrusted strings | Construct it only in trusted adapters; canonical IDs; opaque store binding |
| Application service becomes a god object | Keep use cases thin; delegate domain invariants to existing core/governance modules |
| HARK and Hermes resolve different stores | One documented store binding contract; integration tests using custom paths |
| Cache returns stale or cross-identity results | Complete cache key, bounded TTL, invalidation on writes, identity-isolation tests |
| Performance regression from added abstraction | Keep service in-process and synchronous initially; benchmark before adding async/remote complexity |

## Acceptance criteria

- Every adapter-facing memory operation reaches the same application use case.
- No adapter independently implements memory governance, authorization, or canonical retrieval ranking.
- Generic MCP/core code has no Hermes-specific config discovery.
- A multi-agent store never silently resolves an ambiguous caller for a protected operation.
- HARK reads and writes use the same explicit agent and store binding.
- Two profiles with the same project/query but different agent or store identities cannot share cached results.
- HARK provisioning retries after a failed project/member operation.
- HARK standalone recall never recommends unavailable Hermes tools.
- Existing CLI, MCP, and Hermes behavior remains covered by regression/contract tests.
- Local-first SQLite operation continues to work without a daemon or network service.

## Rollout plan

1. **Foundation:** define AgentContext, result/error types, and application-service facade; add unit tests.
2. **CLI/MCP:** route existing handlers through the facade with no public schema changes.
3. **Hermes:** route plugin/native provider through the facade; preserve hook-specific timing constraints.
4. **HARK:** consolidate its duplicate bridge, fix explicit identity/store binding/cache/provisioning/standalone behavior.
5. **Conformance:** run shared adapter contract tests and full regression suite.
6. **Follow-up RFCs:** remote service, semantic retrieval providers, and storage backend interfaces.

## Open questions before implementation

1. Should the public SDK accept a pre-resolved `AgentContext` only, or also provide a trusted `ContextResolver` helper for common local configuration?
2. Should `store_id` be a configured symbolic name resolved by a registry, or a typed local StoreHandle created by the SDK?
3. Which exact legacy CLI/MCP output fields are relied on by existing HARK and Hermes versions and therefore must be frozen by contract tests?

These questions should be resolved before committing to a public SDK surface. They do not block building the internal facade behind existing adapters.
