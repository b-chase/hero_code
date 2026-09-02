"""Higher-level coordination access contract (Helga-owned).

The low-level immutable ledger lives in ``team_store`` (Hector-owned:
``TeamStore``, events/actors/membership). The bounded team tools and
notification layer operate on a project-scoped *query/command* surface defined
here as ``TeamReader``/``TeamClient`` Protocols. Production uses the
broker-backed client; focused unit tests use :class:`FakeTeamClient`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class InboxItem:
    logical_id: str
    kind: str
    subject: str
    sender: str
    delivery_mode: str
    state: str


@dataclass(frozen=True)
class Snapshot:
    project_id: str
    open_cards: tuple[str, ...] = ()
    open_edges: tuple[str, ...] = ()
    held_leases: tuple[str, ...] = ()
    unread_notifications: int = 0
    open_card_count: int | None = None
    open_edge_count: int | None = None
    held_lease_count: int | None = None


@dataclass(frozen=True)
class Consumption:
    project_id: str
    logical_key: str
    consumer_lineage_id: str
    idempotency_key: str


@dataclass(frozen=True)
class ConsumptionResult:
    consumed: bool
    conflict: bool = False
    reason: str = ""


@dataclass(frozen=True)
class WorkUpdate:
    project_id: str
    actor_lineage_id: str
    declared_state: str


class TeamReader(Protocol):
    def inbox(
        self, project_id: str, lineage_id: str, *, include_resolved: bool = False
    ) -> list[InboxItem]: ...

    def snapshot(self, project_id: str) -> Snapshot: ...

    def list_consumptions(
        self, project_id: str, consumer_lineage_id: str
    ) -> list[Consumption]: ...


class TeamClient(TeamReader, Protocol):
    def action(self, action: str, payload: dict) -> dict: ...

    def record_attempt(
        self, project_id: str, notification_id: str, attempt_no: int, outcome: str
    ) -> None: ...

    def transition_notification(
        self,
        project_id: str,
        notification_id: str,
        from_state: str,
        to_state: str,
    ) -> None: ...

    def insert_consumption(
        self,
        project_id: str,
        logical_key: str,
        consumer_lineage_id: str,
        idempotency_key: str,
        consumed_at: float,
    ) -> ConsumptionResult: ...

    def set_declaration(
        self,
        project_id: str,
        actor_lineage_id: str,
        declared_state: str,
        observed_ts: float,
    ) -> None: ...


class FakeTeamClient:
    """In-memory implementation of ``TeamClient`` for tests and default use."""

    def __init__(self) -> None:
        self._inbox: dict[tuple[str, str], list[InboxItem]] = {}
        self._consumptions: dict[tuple[str, str], list[Consumption]] = {}
        self._attempts: list[tuple[str, str, int, str]] = []
        self._transitions: list[tuple[str, str, str, str]] = []
        self._declarations: list[WorkUpdate] = []
        self._snapshot: dict[str, Snapshot] = {}
        self.notifications: dict[str, dict] = {}
        self._actions: list[tuple[str, dict]] = []

    def action(self, action: str, payload: dict) -> dict:
        self._actions.append((action, dict(payload)))
        return {"accepted": True, "action": action}

    def put_inbox(
        self, project_id: str, lineage_id: str, item: InboxItem
    ) -> None:
        key = (project_id, lineage_id)
        self._inbox.setdefault(key, []).append(item)

    def put_snapshot(self, snapshot: Snapshot) -> None:
        self._snapshot[snapshot.project_id] = snapshot

    def put_notification(self, notification_id: str, state: str) -> None:
        self.notifications[notification_id] = {"state": state}

    def inbox(
        self, project_id: str, lineage_id: str, *, include_resolved: bool = False
    ) -> list[InboxItem]:
        items = self._inbox.get((project_id, lineage_id), [])
        if include_resolved:
            return list(items)
        return [i for i in items if i.state not in {"consumed", "canceled"}]

    def snapshot(self, project_id: str) -> Snapshot:
        return self._snapshot.get(project_id, Snapshot(project_id=project_id))

    def list_consumptions(
        self, project_id: str, consumer_lineage_id: str
    ) -> list[Consumption]:
        return list(self._consumptions.get((project_id, consumer_lineage_id), []))

    def record_attempt(
        self, project_id: str, notification_id: str, attempt_no: int, outcome: str
    ) -> None:
        self._attempts.append((project_id, notification_id, attempt_no, outcome))

    def transition_notification(
        self,
        project_id: str,
        notification_id: str,
        from_state: str,
        to_state: str,
    ) -> None:
        current = self.notifications.get(notification_id, {}).get("state")
        if current is not None and current != from_state:
            raise ValueError(
                f"failed_state_transition {notification_id} "
                f"from={from_state} found={current}"
            )
        self.notifications[notification_id] = {"state": to_state}
        self._transitions.append(
            (project_id, notification_id, from_state, to_state)
        )

    def insert_consumption(
        self,
        project_id: str,
        logical_key: str,
        consumer_lineage_id: str,
        idempotency_key: str,
        consumed_at: float,
    ) -> ConsumptionResult:
        key = (project_id, consumer_lineage_id)
        existing = self._consumptions.get(key, [])
        for c in existing:
            if c.logical_key == logical_key:
                if c.idempotency_key == idempotency_key:
                    return ConsumptionResult(consumed=True, conflict=False)
                return ConsumptionResult(
                    consumed=False, conflict=True, reason="idempotency_conflict"
                )
        existing.append(
            Consumption(
                project_id=project_id,
                logical_key=logical_key,
                consumer_lineage_id=consumer_lineage_id,
                idempotency_key=idempotency_key,
            )
        )
        self._consumptions[key] = existing
        return ConsumptionResult(consumed=True, conflict=False)

    def set_declaration(
        self,
        project_id: str,
        actor_lineage_id: str,
        declared_state: str,
        observed_ts: float,
    ) -> None:
        self._declarations.append(
            WorkUpdate(
                project_id=project_id,
                actor_lineage_id=actor_lineage_id,
                declared_state=declared_state,
            )
        )
