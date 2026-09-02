from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from hero_code import team_dispatch
from hero_code.models import Session
from hero_code.state import StateStore
from hero_code.team_broker import TeamBroker
from hero_code.team_dispatch import TeamNotificationDispatcher
from hero_code.team_store import ProjectIdentity


def setup_resolution(tmp_path: Path, *, wake_policy: str = "active_eligible"):
    broker = TeamBroker(
        db_path=tmp_path / "team.db", socket_path=tmp_path / "team.sock"
    )
    store = broker.store
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = ProjectIdentity(
        "66666666-6666-4666-8666-666666666666",
        str(workspace),
        str(workspace),
        "workspace",
    )
    store.register_project(project)
    operator = store.issue_actor(
        project_id=project.project_id,
        agent_name="operator",
        harness="cli",
        actor_class="operator",
        role="operator",
    )
    producer = store.issue_actor(
        project_id=project.project_id, agent_name="producer", harness="codex"
    )
    waiter = store.issue_actor(
        project_id=project.project_id, agent_name="waiter", harness="codex"
    )
    verifier = store.issue_actor(
        project_id=project.project_id,
        agent_name="verifier",
        harness="opencode",
        actor_class="verifier",
        role="verifier",
    )
    target = workspace / "result.txt"
    target.write_text("done\n")
    work = store.create_work(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=project.project_id,
        idempotency_key="create",
        title="Result ready",
        producer_actor_id=producer.actor_id,
        waiter_actor_id=waiter.actor_id,
        predicate_kind="digest_compare",
        predicate_ref="result.txt",
        wake_policy=wake_policy,
    )
    pin = store.pin_artifact(
        actor_id=producer.actor_id,
        token=producer.token,
        project_id=project.project_id,
        card_id=work["card_id"],
        idempotency_key="pin",
        kind="file_digest",
        ref="result.txt",
        digest=hashlib.sha256(target.read_bytes()).hexdigest(),
    )
    result = store.verify_artifact(
        actor_id=verifier.actor_id,
        token=verifier.token,
        project_id=project.project_id,
        artifact_pin_id=pin["artifact_pin_id"],
        idempotency_key="verify",
    )
    state = StateStore(tmp_path / "state")
    state.create("waiter", "codex", workspace)
    return broker, state, result


def notification_state(broker: TeamBroker) -> tuple[str, int]:
    with broker.store._connect(readonly=True) as conn:
        state = conn.execute("SELECT state FROM notifications").fetchone()["state"]
        attempts = conn.execute("SELECT COUNT(*) AS n FROM notification_attempts").fetchone()["n"]
    return state, attempts


def test_safe_detached_boundary_delivers_once(monkeypatch, tmp_path: Path) -> None:
    broker, state, _ = setup_resolution(tmp_path)
    dispatcher = TeamNotificationDispatcher(broker)
    times = iter([100.0, 100.5, 101.0])
    deliveries = []
    monkeypatch.setattr(team_dispatch, "StateStore", lambda: state)
    monkeypatch.setattr(team_dispatch.time, "time", lambda: next(times))
    monkeypatch.setattr(team_dispatch.tmux, "has_session", lambda _name: True)
    monkeypatch.setattr(
        team_dispatch.tmux,
        "status",
        lambda _session: SimpleNamespace(attached=False),
    )
    monkeypatch.setattr(team_dispatch.tmux, "capture_pane", lambda *_a, **_k: "›")
    monkeypatch.setattr(
        team_dispatch.tmux,
        "deliver_text",
        lambda session, text, press_enter=True: (
            deliveries.append((session.name, text, press_enter))
            or SimpleNamespace(submitted_to_tui=True)
        ),
    )

    dispatcher.tick()
    assert notification_state(broker) == ("queued", 0)
    dispatcher.tick()
    assert notification_state(broker) == ("delivered", 1)
    dispatcher.tick()
    assert len(deliveries) == 1


def test_rapid_broker_ticks_preserve_full_stability_window(
    monkeypatch, tmp_path: Path
) -> None:
    broker, state, _ = setup_resolution(tmp_path)
    dispatcher = TeamNotificationDispatcher(broker)
    times = iter([100.0, 100.1, 100.2, 100.5])
    deliveries = []
    monkeypatch.setattr(team_dispatch, "StateStore", lambda: state)
    monkeypatch.setattr(team_dispatch.time, "time", lambda: next(times))
    monkeypatch.setattr(team_dispatch.tmux, "has_session", lambda _name: True)
    monkeypatch.setattr(
        team_dispatch.tmux,
        "status",
        lambda _session: SimpleNamespace(attached=False),
    )
    monkeypatch.setattr(team_dispatch.tmux, "capture_pane", lambda *_a, **_k: "›")
    monkeypatch.setattr(
        team_dispatch.tmux,
        "deliver_text",
        lambda *_a, **_k: (
            deliveries.append(1) or SimpleNamespace(submitted_to_tui=True)
        ),
    )
    dispatcher.tick()
    dispatcher.tick()
    dispatcher.tick()
    assert deliveries == []
    dispatcher.tick()
    assert deliveries == [1]


def test_attached_client_retains_queue_and_badge(monkeypatch, tmp_path: Path) -> None:
    broker, state, _ = setup_resolution(tmp_path)
    dispatcher = TeamNotificationDispatcher(broker)
    times = iter([100.0, 100.5])
    monkeypatch.setattr(team_dispatch, "StateStore", lambda: state)
    monkeypatch.setattr(team_dispatch.time, "time", lambda: next(times))
    monkeypatch.setattr(team_dispatch.tmux, "has_session", lambda _name: True)
    monkeypatch.setattr(
        team_dispatch.tmux,
        "status",
        lambda _session: SimpleNamespace(attached=True),
    )
    monkeypatch.setattr(team_dispatch.tmux, "capture_pane", lambda *_a, **_k: "›")
    monkeypatch.setattr(
        team_dispatch.tmux,
        "deliver_text",
        lambda *_a, **_k: pytest.fail("attached session was preempted"),
    )
    dispatcher.tick()
    dispatcher.tick()
    assert notification_state(broker) == ("queued", 1)


def test_unknown_submission_becomes_ambiguous_and_never_reinjects(
    monkeypatch, tmp_path: Path
) -> None:
    broker, state, _ = setup_resolution(tmp_path)
    dispatcher = TeamNotificationDispatcher(broker)
    times = iter([100.0, 100.5, 101.0])
    deliveries = []
    monkeypatch.setattr(team_dispatch, "StateStore", lambda: state)
    monkeypatch.setattr(team_dispatch.time, "time", lambda: next(times))
    monkeypatch.setattr(team_dispatch.tmux, "has_session", lambda _name: True)
    monkeypatch.setattr(
        team_dispatch.tmux,
        "status",
        lambda _session: SimpleNamespace(attached=False),
    )
    monkeypatch.setattr(team_dispatch.tmux, "capture_pane", lambda *_a, **_k: "›")
    monkeypatch.setattr(
        team_dispatch.tmux,
        "deliver_text",
        lambda *_a, **_k: (
            deliveries.append(1) or SimpleNamespace(submitted_to_tui=False)
        ),
    )
    dispatcher.tick()
    dispatcher.tick()
    assert notification_state(broker) == ("ambiguous", 1)
    dispatcher.tick()
    assert deliveries == [1]


def test_passive_notification_never_reads_or_injects(monkeypatch, tmp_path: Path) -> None:
    broker, state, _ = setup_resolution(tmp_path, wake_policy="passive")
    dispatcher = TeamNotificationDispatcher(broker)
    monkeypatch.setattr(team_dispatch, "StateStore", lambda: state)
    monkeypatch.setattr(
        team_dispatch.tmux,
        "capture_pane",
        lambda *_a, **_k: pytest.fail("passive notification inspected the pane"),
    )
    dispatcher.tick()
    assert notification_state(broker) == ("queued", 0)
