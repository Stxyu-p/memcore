"""Trusted, immutable execution context for MemCore application operations.

Adapters are responsible for resolving these values from trusted host
configuration or authenticated identity. Never construct an AgentContext from
model-controlled identity or store-selection arguments.
"""
from __future__ import annotations

from dataclasses import dataclass


def _required_identifier(name: str, value: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{name} must not be blank")
    return normalized


def _optional_metadata(name: str, value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string or None")
    normalized = value.strip()
    return normalized or None


@dataclass(frozen=True, slots=True)
class AgentContext:
    """Resolved identity and scope for one MemCore application operation.

    agent_id, project_id, and store_id must be resolved by a trusted adapter.
    store_id is an opaque configured binding, not a filesystem path. Project
    membership and memory ownership must still be enforced by the
    application/domain layer; this value object grants no permissions.
    """

    agent_id: str
    project_id: str
    store_id: str = "default"
    profile_id: str | None = None
    workspace: str | None = None
    session_id: str | None = None

    def __post_init__(self) -> None:
        for name in ("agent_id", "project_id", "store_id"):
            object.__setattr__(
                self,
                name,
                _required_identifier(name, getattr(self, name)),
            )

        for name in ("profile_id", "workspace", "session_id"):
            object.__setattr__(
                self,
                name,
                _optional_metadata(name, getattr(self, name)),
            )
