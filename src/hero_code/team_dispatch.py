"""hcd integration for passive-first HC Team notifications."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from typing import Any

from . import tmux
from .state import StateStore
from .team_broker import TeamBroker
from .team_notify import SAFE_BOUNDARY_POLL_INTERVAL_S, classify, plan_dispatch


@dataclass(frozen=True)
class _Observation:
    pane: str
    timestamp: float


class TeamNotificationDispatcher:
    """Deliver only after two stable, detached, harness-recognized observations."""

    def __init__(self, broker: TeamBroker):
        self.broker = broker
        self._observations: dict[str, _Observation] = {}

    @staticmethod
    def _backoff_ready(row: dict[str, Any], now: float) -> bool:
        last_ms = row.get("last_attempt_at")
        if last_ms is None:
            return True
        attempts = max(int(row.get("attempt_count") or 0), 1)
        delay = min(5.0 * (2 ** (attempts - 1)), 300.0)
        return now >= (int(last_ms) / 1000.0) + delay

    @staticmethod
    def _evidence(verdict) -> dict[str, Any]:
        value = asdict(verdict)
        # Ledger payloads intentionally reject floats.
        value["observation_time_before_ms"] = int(
            value.pop("observation_time_before") * 1000
        )
        value["observation_time_after_ms"] = int(
            value.pop("observation_time_after") * 1000
        )
        value["reason_codes"] = list(value["reason_codes"])
        return value

    def tick(self) -> None:
        now = time.time()
        self._reconcile_stale_dispatching()
        sessions = StateStore()
        for row in self.broker.store.queued_notifications():
            notification_id = row["id"]
            if row["delivery_mode"] != "active_eligible":
                self._observations.pop(notification_id, None)
                continue
            if not self._backoff_ready(row, now):
                continue
            target_name = row.get("target_name")
            try:
                session = sessions.resolve(target_name) if target_name else None
                if session is None or not tmux.has_session(session.tmux_session):
                    raise LookupError("target session missing")
                status = tmux.status(session)
                # ANSI intensity is part of the safety evidence: Codex renders
                # idle suggestion placeholders as dim text, unlike real
                # unsent composer input. Other capture consumers remain plain.
                pane = tmux.capture_pane(session, lines=30, preserve_styles=True)
            except Exception:
                self._record_retained(
                    row,
                    outcome="unknown",
                    evidence={"classification": "unknown", "reason_codes": ["target_missing"]},
                )
                continue
            current = _Observation(pane=pane, timestamp=now)
            previous = self._observations.get(notification_id)
            if previous is None:
                self._observations[notification_id] = current
                continue
            # Preserve the first observation until the minimum evidence window
            # elapses. Under sustained broker traffic hcd may loop faster than
            # 400 ms; replacing the sample on every tick would starve an idle
            # notification forever.
            if now - previous.timestamp < SAFE_BOUNDARY_POLL_INTERVAL_S:
                continue
            self._observations[notification_id] = current
            verdict = classify(
                session.harness,
                attached=status.attached,
                before=previous.pane,
                after=current.pane,
                before_ts=previous.timestamp,
                after_ts=current.timestamp,
            )
            decision = plan_dispatch(
                delivery_mode=row["delivery_mode"],
                classification=verdict.classification,
                reason_codes=verdict.reason_codes,
                harness=session.harness,
                logical_id=row["logical_id"],
                sender=row["producer_name"],
                attempt_no=int(row["attempt_count"] or 0) + 1,
                now=now,
            )
            evidence = self._evidence(verdict)
            if decision.action != "active_directive":
                self._record_retained(row, outcome=verdict.classification, evidence=evidence)
                continue
            credential = self.broker.system_credential(row["project_id"])
            attempt_no = int(row["attempt_count"] or 0) + 1
            self.broker.store.record_notification_attempt(
                actor_id=credential.actor_id,
                token=credential.token,
                project_id=row["project_id"],
                notification_id=notification_id,
                idempotency_key=f"dispatch:{notification_id}:{attempt_no}:safe",
                outcome="safe_boundary",
                evidence=evidence,
            )
            self.broker.store.transition_notification(
                actor_id=credential.actor_id,
                token=credential.token,
                project_id=row["project_id"],
                notification_id=notification_id,
                state="dispatching",
                idempotency_key=f"dispatch:{notification_id}:{attempt_no}:begin",
                evidence=evidence,
            )
            try:
                delivery = tmux.deliver_text(session, decision.directive or "", press_enter=True)
                delivered = delivery.submitted_to_tui
            except Exception:
                delivered = False
            self.broker.store.transition_notification(
                actor_id=credential.actor_id,
                token=credential.token,
                project_id=row["project_id"],
                notification_id=notification_id,
                state="delivered" if delivered else "ambiguous",
                idempotency_key=(
                    f"dispatch:{notification_id}:{attempt_no}:"
                    f"{'delivered' if delivered else 'ambiguous'}"
                ),
                evidence=evidence,
            )
            self._observations.pop(notification_id, None)

    def _record_retained(
        self, row: dict[str, Any], *, outcome: str, evidence: dict[str, Any]
    ) -> None:
        credential = self.broker.system_credential(row["project_id"])
        attempt_no = int(row.get("attempt_count") or 0) + 1
        self.broker.store.record_notification_attempt(
            actor_id=credential.actor_id,
            token=credential.token,
            project_id=row["project_id"],
            notification_id=row["id"],
            idempotency_key=f"dispatch:{row['id']}:{attempt_no}:{outcome}",
            outcome=outcome,
            evidence=evidence,
        )

    def _reconcile_stale_dispatching(self) -> None:
        """Move crash-stranded ``dispatching`` rows to ``ambiguous``.

        A broker crash after committing ``dispatching`` but before the final
        outcome would otherwise orphan the notification (it is neither
        ``queued`` nor returned by the delivery loop). Reconcile to
        ``ambiguous`` only — never re-inject, never re-queue.
        """
        for row in self.broker.store.stale_dispatching_notifications():
            project_id = row["project_id"]
            notification_id = row["notification_id"]
            dispatched_ms = row["dispatched_ms"]
            credential = self.broker.system_credential(project_id)
            self.broker.store.transition_notification(
                actor_id=credential.actor_id,
                token=credential.token,
                project_id=project_id,
                notification_id=notification_id,
                state="ambiguous",
                idempotency_key=f"reconcile:{notification_id}:{dispatched_ms}",
                evidence={
                    "classification": "unknown",
                    "reason_codes": ["crashed_dispatch_reconciled"],
                },
            )
