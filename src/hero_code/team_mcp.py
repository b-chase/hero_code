"""Compact, bounded team MCP tool functions.

Thin wrappers over the ``TeamReader``/``TeamClient`` storage protocols. Payloads
are kept small (obligations and newly-resolved dependencies only; never a full
board/thread dump). General thread/message mutation is not implemented here and
fails loudly to signal that it is deferred.
"""

from __future__ import annotations

from typing import Any

from .team_client import TeamClient, TeamReader
from .team_notify import team_tool_name

_ALLOWED_DECLARATIONS = frozenset(
    {"working", "waiting", "question", "completion_claim"}
)

_DECLARATION_ERR = f"declared_state must be one of {sorted(_ALLOWED_DECLARATIONS)}"
_ALLOWED_ACTIONS = frozenset(
    {"create", "pin", "verify", "consume", "reopen", "cancel", "checkpoint"}
)


def team_inbox(
    client: TeamReader,
    *,
    project_id: str,
    lineage_id: str,
    include_resolved: bool = False,
) -> list[dict[str, Any]]:
    """Return the caller's actionable unread obligations/resolutions, compactly."""
    items = client.inbox(
        project_id, lineage_id, include_resolved=include_resolved
    )
    return [
        {
            "logical_id": i.logical_id,
            "kind": i.kind,
            "subject": i.subject,
            "sender": i.sender,
            "state": i.state,
        }
        for i in items
    ]


def team_snapshot(client: TeamReader, *, project_id: str) -> dict[str, Any]:
    """Return a compact board/dependency/lease summary for one project."""
    snap = client.snapshot(project_id)
    return {
        "project_id": snap.project_id,
        "open_cards": (
            snap.open_card_count
            if snap.open_card_count is not None
            else len(snap.open_cards)
        ),
        "open_edges": (
            snap.open_edge_count
            if snap.open_edge_count is not None
            else len(snap.open_edges)
        ),
        "held_leases": (
            snap.held_lease_count
            if snap.held_lease_count is not None
            else len(snap.held_leases)
        ),
        "unread_notifications": snap.unread_notifications,
    }


def work_update(
    client: TeamClient,
    *,
    project_id: str,
    declared_state: str,
    observed_ts: float,
    lineage_id: str,
) -> dict[str, Any]:
    """Record a semantic-stop declaration (question/wait/handoff/completion)."""
    if declared_state not in _ALLOWED_DECLARATIONS:
        raise ValueError(_DECLARATION_ERR)
    client.set_declaration(
        project_id=project_id,
        actor_lineage_id=lineage_id,
        declared_state=declared_state,
        observed_ts=observed_ts,
    )
    return {"recorded": True, "declared_state": declared_state}


def team_action(client: TeamClient, *, action: str, payload: dict) -> dict[str, Any]:
    """Run one typed pilot mutation; general posts and resource automation stay out."""
    if action not in _ALLOWED_ACTIONS:
        raise ValueError(f"action must be one of {sorted(_ALLOWED_ACTIONS)}")
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    return client.action(action, payload)


def team_post(*args: Any, **kwargs: Any) -> dict[str, Any]:
    raise NotImplementedError(
        "general thread/message mutation is schema-reserved and deferred; "
        "only the bounded inbox/snapshot/work_update surface is available"
    )
