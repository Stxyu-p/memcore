'''Application-level entry point for governed MemCore operations.

Adapters resolve a trusted AgentContext and call this service. The service
selects a configured store binding and delegates domain behavior to the
existing MemCore client, preserving its membership and ownership checks.
'''
from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .client import MemCore
from .context import AgentContext


StoreResolver = Mapping[str, str | Path] | Callable[[str], str | Path]


class MemoryApplication:
    '''Use-case facade shared by transport and host adapters.

    Store paths are supplied only by trusted application configuration through
    db_path or store_resolver. A caller-provided AgentContext can select only
    an opaque binding name; it cannot supply a filesystem path.
    '''

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        store_resolver: StoreResolver | None = None,
    ) -> None:
        self._default_db_path = db_path
        self._store_resolver = store_resolver

    def _resolve_db_path(self, context: AgentContext) -> str | Path | None:
        if not isinstance(context, AgentContext):
            raise TypeError("context must be an AgentContext")

        if context.store_id == "default":
            return self._default_db_path

        resolver = self._store_resolver
        if resolver is None:
            raise ValueError(f"unknown store binding: {context.store_id}")

        try:
            if isinstance(resolver, Mapping):
                path = resolver[context.store_id]
            else:
                path = resolver(context.store_id)
        except (KeyError, LookupError) as exc:
            raise ValueError(f"unknown store binding: {context.store_id}") from exc

        if not isinstance(path, (str, Path)) or not str(path).strip():
            raise ValueError(f"store resolver returned an invalid path for: {context.store_id}")
        return path

    def _client(self, context: AgentContext) -> MemCore:
        return MemCore(
            db_path=self._resolve_db_path(context),
            project=context.project_id,
            agent=context.agent_id,
            auto_provision=False,
        )

    def remember(
        self,
        context: AgentContext,
        content: str,
        **options: Any,
    ) -> str:
        with self._client(context) as client:
            return client.remember(content, **options)

    def recall(
        self,
        context: AgentContext,
        query: str = "",
        **options: Any,
    ) -> list[dict[str, Any]]:
        with self._client(context) as client:
            return client.search(query, **options)

    def get(
        self,
        context: AgentContext,
        memory_ids: list[str] | tuple[str, ...] | str,
        **options: Any,
    ) -> list[dict[str, Any]]:
        with self._client(context) as client:
            return client.get(memory_ids, **options)

    def promote(self, context: AgentContext, memory_id: str) -> None:
        with self._client(context) as client:
            client.promote(memory_id)

    def supersede(
        self,
        context: AgentContext,
        memory_id: str,
        new_content: str,
        **options: Any,
    ) -> str:
        with self._client(context) as client:
            return client.supersede(memory_id, new_content, **options)

    def reject(
        self,
        context: AgentContext,
        memory_id: str,
        reason: str = "rejected",
    ) -> None:
        with self._client(context) as client:
            client.reject(memory_id, reason=reason)

    def feedback(
        self,
        context: AgentContext,
        memory_id: str,
        outcome: str,
    ) -> dict[str, Any]:
        with self._client(context) as client:
            return client.feedback(memory_id, outcome)
