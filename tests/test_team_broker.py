from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from hero_code import cmd_team
from hero_code.state import StateStore
from hero_code.team_broker import (
    BrokerClient,
    TeamBroker,
    bootstrap_operator,
)
from hero_code.team_store import TeamError


@pytest.fixture
def broker(tmp_path: Path):
    value = TeamBroker(
        db_path=tmp_path / "team.db",
        socket_path=tmp_path / "team.sock",
    )
    value.start()
    thread = threading.Thread(target=value.serve_forever, daemon=True)
    thread.start()
    try:
        yield value
    finally:
        value.close()
        thread.join(timeout=2)


def test_broker_bootstrap_ping_and_secret_file_permissions(
    broker: TeamBroker, tmp_path: Path
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    credential_path = tmp_path / "credentials" / "operator.json"
    client = bootstrap_operator(
        workspace,
        socket_path=broker.socket_path,
        credential_path=credential_path,
        explicit_project_id="33333333-3333-4333-8333-333333333333",
    )
    ping = client.request("ping")
    assert ping["role"] == "operator"
    assert credential_path.stat().st_mode & 0o777 == 0o600
    token = json.loads(credential_path.read_text())["token"]
    assert token not in broker.store.path.read_bytes().decode("utf-8", errors="ignore")


def test_non_git_explicit_binding_is_reused_without_repeating_uuid(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    workspace = tmp_path / "plain"
    workspace.mkdir()
    broker = TeamBroker()
    broker.start()
    thread = threading.Thread(target=broker.serve_forever, daemon=True)
    thread.start()
    try:
        first = bootstrap_operator(
            workspace,
            explicit_project_id="99999999-9999-4999-8999-999999999999",
        )
        second = bootstrap_operator(workspace)
        assert first.credential["project_id"] == second.credential["project_id"]
    finally:
        broker.close()
        thread.join(timeout=2)


def test_broker_fails_loudly_when_down(tmp_path: Path) -> None:
    client = BrokerClient(
        socket_path=tmp_path / "missing.sock",
        credential={"actor_id": "a", "token": "b", "project_id": "p"},
        timeout=0.05,
    )
    with pytest.raises(TeamError, match="BROKER_UNAVAILABLE"):
        client.request("ping")


def test_closed_broker_cannot_race_into_reopening_socket(tmp_path: Path) -> None:
    socket_path = tmp_path / "closed.sock"
    broker = TeamBroker(db_path=tmp_path / "closed.db", socket_path=socket_path)
    broker.start()
    broker.close()
    thread = threading.Thread(target=broker.serve_forever, daemon=True)
    thread.start()
    thread.join(timeout=2)
    assert not thread.is_alive()
    assert not socket_path.exists()


def test_broker_registration_and_workflow(broker: TeamBroker, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    operator = bootstrap_operator(
        workspace,
        socket_path=broker.socket_path,
        credential_path=tmp_path / "operator.json",
        explicit_project_id="44444444-4444-4444-8444-444444444444",
    )
    producer = operator.request(
        "register_actor",
        args={"agent_name": "producer", "harness": "codex"},
    )
    waiter = operator.request(
        "register_actor",
        args={"agent_name": "waiter", "harness": "claude"},
    )
    value = operator.request(
        "create_work",
        args={
            "idempotency_key": "work-1",
            "title": "Build it",
            "producer_actor_id": producer["actor_id"],
            "waiter_actor_id": waiter["actor_id"],
            "predicate_kind": "digest_compare",
            "predicate_ref": "result.txt",
        },
    )
    assert value["status"] == "active"
    status = operator.request("status")
    assert status["cards"][0]["title"] == "Build it"


def test_broker_client_compact_action_surface(broker: TeamBroker, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace-action"
    workspace.mkdir()
    operator = bootstrap_operator(
        workspace,
        socket_path=broker.socket_path,
        credential_path=tmp_path / "operator-action.json",
        explicit_project_id="77777777-7777-4777-8777-777777777777",
    )
    operator.request(
        "register_actor", args={"agent_name": "producer", "harness": "codex"}
    )
    operator.request(
        "register_actor", args={"agent_name": "waiter", "harness": "claude"}
    )
    value = operator.action(
        "create",
        {
            "title": "Typed action",
            "producer": "producer",
            "waiter": "waiter",
            "predicate_kind": "digest_compare",
            "predicate_ref": "result.txt",
        },
    )
    assert value["status"] == "active"
    snapshot = operator.snapshot(operator.credential["project_id"])
    assert snapshot.open_card_count == 1
    assert snapshot.open_edge_count == 1
    assert snapshot.held_lease_count == 0


def test_broker_rejects_bad_token(broker: TeamBroker, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    operator = bootstrap_operator(
        workspace,
        socket_path=broker.socket_path,
        credential_path=tmp_path / "operator.json",
        explicit_project_id="55555555-5555-4555-8555-555555555555",
    )
    bad = BrokerClient(
        socket_path=broker.socket_path,
        credential=operator.credential | {"token": "wrong"},
    )
    with pytest.raises(TeamError, match="AUTH_FAILED"):
        bad.request("ping")


def test_session_restart_gets_fresh_actor_same_lineage_without_token_in_env(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    workspace = tmp_path / "repo"
    workspace.mkdir()
    import subprocess

    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    broker = TeamBroker()
    broker.start()
    thread = threading.Thread(target=broker.serve_forever, daemon=True)
    thread.start()
    try:
        session = StateStore(tmp_path / "state").create("agent", "codex", workspace)
        first_env = cmd_team.provision_session(session)
        credential_file = Path(first_env["HC_TEAM_CREDENTIAL_FILE"])
        first = json.loads(credential_file.read_text())
        second_env = cmd_team.provision_session(session)
        second = json.loads(credential_file.read_text())
        assert first["actor_id"] != second["actor_id"]
        assert first["context_lineage_id"] == second["context_lineage_id"]
        assert "token" not in " ".join(
            f"{key}={value}" for key, value in second_env.items()
        )
        with pytest.raises(TeamError, match="AUTH_FAILED"):
            broker.store.authenticate(
                first["actor_id"], first["token"], project_id=first["project_id"]
            )
        broker.store.authenticate(
            second["actor_id"], second["token"], project_id=second["project_id"]
        )
    finally:
        broker.close()
        thread.join(timeout=2)
