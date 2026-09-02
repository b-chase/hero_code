from __future__ import annotations

import hashlib
import sqlite3
import subprocess
from pathlib import Path

import pytest

from hero_code.team_store import (
    ProjectIdentity,
    TeamError,
    TeamStore,
    canonical_json,
    resolve_project_identity,
)


def project(root: Path, name: str = "project") -> ProjectIdentity:
    root.mkdir(parents=True, exist_ok=True)
    return ProjectIdentity(
        "11111111-1111-4111-8111-111111111111",
        str(root),
        str(root),
        name,
    )


def setup_store(tmp_path: Path):
    store = TeamStore(tmp_path / "team.db")
    value = project(tmp_path / "workspace")
    store.register_project(value)
    operator = store.issue_actor(
        project_id=value.project_id,
        agent_name="operator",
        harness="cli",
        actor_class="operator",
        role="operator",
    )
    producer = store.issue_actor(
        project_id=value.project_id,
        agent_name="producer",
        harness="codex",
    )
    waiter = store.issue_actor(
        project_id=value.project_id,
        agent_name="waiter",
        harness="claude",
    )
    verifier = store.issue_actor(
        project_id=value.project_id,
        agent_name="verifier",
        harness="opencode",
        actor_class="verifier",
        role="verifier",
    )
    return store, value, operator, producer, waiter, verifier


def create_file_work(store, value, operator, producer, waiter, *, risk="low"):
    target = Path(value.root_dir) / "answer.txt"
    target.write_text("ready\n")
    work = store.create_work(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        idempotency_key="create-1",
        title="Produce the answer",
        producer_actor_id=producer.actor_id,
        waiter_actor_id=waiter.actor_id,
        predicate_kind="digest_compare",
        predicate_ref="answer.txt",
        risk_class=risk,
    )
    pin = store.pin_artifact(
        actor_id=producer.actor_id,
        token=producer.token,
        project_id=value.project_id,
        card_id=work["card_id"],
        idempotency_key="pin-1",
        kind="file_digest",
        ref="answer.txt",
        digest=hashlib.sha256(target.read_bytes()).hexdigest(),
    )
    return work, pin


def test_canonical_json_rejects_float() -> None:
    assert canonical_json({"b": 2, "a": 1}) == '{"a":1,"b":2}'
    with pytest.raises(TeamError, match="PAYLOAD_NON_INTEGRAL_NUMBER"):
        canonical_json({"bad": 1.5})


def test_card_and_artifact_fields_are_bounded(tmp_path: Path) -> None:
    store, value, operator, producer, waiter, _ = setup_store(tmp_path)
    with pytest.raises(TeamError, match="card title"):
        store.create_work(
            actor_id=operator.actor_id,
            token=operator.token,
            project_id=value.project_id,
            idempotency_key="oversized-title",
            title="x" * 241,
            producer_actor_id=producer.actor_id,
            waiter_actor_id=waiter.actor_id,
            predicate_kind="digest_compare",
            predicate_ref="answer.txt",
        )
    work = store.create_work(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        idempotency_key="bounded-work",
        title="Bounded",
        producer_actor_id=producer.actor_id,
        waiter_actor_id=waiter.actor_id,
        predicate_kind="digest_compare",
        predicate_ref="answer.txt",
    )
    with pytest.raises(TeamError, match="digest"):
        store.pin_artifact(
            actor_id=producer.actor_id,
            token=producer.token,
            project_id=value.project_id,
            card_id=work["card_id"],
            idempotency_key="bad-digest",
            kind="file_digest",
            ref="answer.txt",
            digest="not-a-digest",
        )


def test_full_intent_idempotency_and_event_immutability(tmp_path: Path) -> None:
    store, value, operator, producer, waiter, _ = setup_store(tmp_path)
    first = store.create_work(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        idempotency_key="same",
        title="One",
        producer_actor_id=producer.actor_id,
        waiter_actor_id=waiter.actor_id,
        predicate_kind="digest_compare",
        predicate_ref="answer.txt",
    )
    again = store.create_work(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        idempotency_key="same",
        title="One",
        producer_actor_id=producer.actor_id,
        waiter_actor_id=waiter.actor_id,
        predicate_kind="digest_compare",
        predicate_ref="answer.txt",
    )
    assert first["event"].seq == again["event"].seq == 1
    assert first["event"].context_lineage_id == operator.context_lineage_id
    restarted_operator = store.issue_actor(
        project_id=value.project_id,
        agent_name="operator",
        harness="cli-v2",
        actor_class="operator",
        role="operator",
    )
    after_restart = store.create_work(
        actor_id=restarted_operator.actor_id,
        token=restarted_operator.token,
        project_id=value.project_id,
        idempotency_key="same",
        title="One",
        producer_actor_id=producer.actor_id,
        waiter_actor_id=waiter.actor_id,
        predicate_kind="digest_compare",
        predicate_ref="answer.txt",
    )
    assert after_restart["event"].seq == first["event"].seq
    store.revoke_actor(producer.actor_id)
    store.revoke_actor(waiter.actor_id)
    replacement_producer = store.issue_actor(
        project_id=value.project_id, agent_name="producer", harness="opencode"
    )
    replacement_waiter = store.issue_actor(
        project_id=value.project_id, agent_name="waiter", harness="antigravity"
    )
    after_team_restart = store.create_work(
        actor_id=restarted_operator.actor_id,
        token=restarted_operator.token,
        project_id=value.project_id,
        idempotency_key="same",
        title="One",
        producer_actor_id=replacement_producer.actor_id,
        waiter_actor_id=replacement_waiter.actor_id,
        predicate_kind="digest_compare",
        predicate_ref="answer.txt",
    )
    assert after_team_restart["event"].seq == first["event"].seq
    with pytest.raises(TeamError, match="IDEMPOTENCY_CONFLICT"):
        store.create_work(
            actor_id=restarted_operator.actor_id,
            token=restarted_operator.token,
            project_id=value.project_id,
            idempotency_key="same",
            title="Different",
            producer_actor_id=replacement_producer.actor_id,
            waiter_actor_id=replacement_waiter.actor_id,
            predicate_kind="digest_compare",
            predicate_ref="answer.txt",
        )
    with sqlite3.connect(store.path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="events_are_immutable"):
            conn.execute("UPDATE events SET subject='tampered' WHERE seq=1")


def test_membership_blocks_cross_project_and_suspension(tmp_path: Path) -> None:
    store, value, operator, producer, waiter, _ = setup_store(tmp_path)
    second = ProjectIdentity(
        "22222222-2222-4222-8222-222222222222",
        str(tmp_path / "two"),
        str(tmp_path / "two"),
        "two",
    )
    store.register_project(second)
    with pytest.raises(TeamError, match="NOT_MEMBER"):
        store.append_event(
            actor_id=operator.actor_id,
            token=operator.token,
            project_id=second.project_id,
            idempotency_key="cross",
            kind="checkpoint.created",
            subject="x",
            payload={"checkpoint_id": "x", "root_hash": "0" * 64, "depth": 0},
        )
    store.suspend_membership(value.project_id, operator.actor_id)
    with pytest.raises(TeamError, match="NOT_MEMBER"):
        store.create_work(
            actor_id=operator.actor_id,
            token=operator.token,
            project_id=value.project_id,
            idempotency_key="blocked",
            title="No",
            producer_actor_id=producer.actor_id,
            waiter_actor_id=waiter.actor_id,
            predicate_kind="digest_compare",
            predicate_ref="answer.txt",
        )


def test_verified_flow_survives_waiter_restart_and_consumes_once(tmp_path: Path) -> None:
    store, value, operator, producer, waiter, verifier = setup_store(tmp_path)
    work, pin = create_file_work(store, value, operator, producer, waiter)
    result = store.verify_artifact(
        actor_id=verifier.actor_id,
        token=verifier.token,
        project_id=value.project_id,
        artifact_pin_id=pin["artifact_pin_id"],
        idempotency_key="verify-1",
    )
    assert result["result"] == "verified"
    restarted = store.issue_actor(
        project_id=value.project_id,
        agent_name="waiter",
        harness="antigravity",
    )
    assert restarted.actor_id != waiter.actor_id
    assert restarted.context_lineage_id == waiter.context_lineage_id
    inbox = store.inbox(
        actor_id=restarted.actor_id,
        token=restarted.token,
        project_id=value.project_id,
    )
    assert [item["logical_id"] for item in inbox] == [result["logical_id"]]
    first = store.consume_notification(
        actor_id=restarted.actor_id,
        token=restarted.token,
        project_id=value.project_id,
        logical_id=result["logical_id"],
        idempotency_key="consume-1",
    )
    store.revoke_actor(restarted.actor_id)
    second_restart = store.issue_actor(
        project_id=value.project_id,
        agent_name="waiter",
        harness="opencode",
    )
    second = store.consume_notification(
        actor_id=second_restart.actor_id,
        token=second_restart.token,
        project_id=value.project_id,
        logical_id=result["logical_id"],
        idempotency_key="consume-1",
    )
    assert first["event"].seq == second["event"].seq
    assert store.inbox(
        actor_id=second_restart.actor_id,
        token=second_restart.token,
        project_id=value.project_id,
    ) == []
    assert store.project_status(value.project_id)["cards"][0]["status"] == "closed"


def test_high_risk_self_verification_is_rejected(tmp_path: Path) -> None:
    store, value, operator, producer, waiter, _ = setup_store(tmp_path)
    _work, pin = create_file_work(
        store, value, operator, producer, waiter, risk="high"
    )
    with pytest.raises(TeamError, match="VERIFIER_AUTHORITY_VIOLATION"):
        store.verify_artifact(
            actor_id=producer.actor_id,
            token=producer.token,
            project_id=value.project_id,
            artifact_pin_id=pin["artifact_pin_id"],
            idempotency_key="self-verify",
        )


def test_environment_skew_is_stale_and_attempt_history_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, value, operator, producer, waiter, verifier = setup_store(tmp_path)
    producer_env = {
        "git_head": "producer-head",
        "host_boot_id": "boot-a",
        "mount_namespace": "mnt:[1]",
        "runtime_fingerprint": "runtime-a",
        "observed_at": 1,
    }
    monkeypatch.setattr(store, "verifier_environment", lambda _root: producer_env)
    _work, pin = create_file_work(store, value, operator, producer, waiter)

    verifier_env = producer_env | {"mount_namespace": "mnt:[2]", "observed_at": 2}
    monkeypatch.setattr(store, "verifier_environment", lambda _root: verifier_env)
    stale = store.verify_artifact(
        actor_id=verifier.actor_id,
        token=verifier.token,
        project_id=value.project_id,
        artifact_pin_id=pin["artifact_pin_id"],
        idempotency_key="verify-skewed",
    )
    assert stale["result"] == "stale"
    assert stale["notification_id"] is None

    restored_env = producer_env | {"observed_at": 3}
    monkeypatch.setattr(store, "verifier_environment", lambda _root: restored_env)
    verified = store.verify_artifact(
        actor_id=verifier.actor_id,
        token=verifier.token,
        project_id=value.project_id,
        artifact_pin_id=pin["artifact_pin_id"],
        idempotency_key="verify-restored",
    )
    assert verified["result"] == "verified"
    with store._connect(readonly=True) as conn:
        attempts = conn.execute(
            "SELECT result FROM verification_attempts ORDER BY origin_seq"
        ).fetchall()
    assert [row["result"] for row in attempts] == ["stale", "verified"]


def test_verifier_io_failure_is_recorded_without_stranding_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, value, operator, producer, waiter, verifier = setup_store(tmp_path)
    work, pin = create_file_work(store, value, operator, producer, waiter)

    def unreadable(_path):
        raise PermissionError("synthetic verifier denial")

    monkeypatch.setattr(store, "_sha256_file", unreadable)
    result = store.verify_artifact(
        actor_id=verifier.actor_id,
        token=verifier.token,
        project_id=value.project_id,
        artifact_pin_id=pin["artifact_pin_id"],
        idempotency_key="verify-unreadable",
    )
    assert result["result"] == "failed"
    status = store.project_status(value.project_id)["cards"][0]
    assert status["id"] == work["card_id"]
    assert status["status"] == "completion_claimed"


def test_pin_and_verification_retries_survive_actor_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, value, operator, producer, waiter, verifier = setup_store(tmp_path)
    target = Path(value.root_dir) / "answer.txt"
    target.write_text("ready\n")
    work = store.create_work(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        idempotency_key="restart-work",
        title="Restart-safe delivery",
        producer_actor_id=producer.actor_id,
        waiter_actor_id=waiter.actor_id,
        predicate_kind="digest_compare",
        predicate_ref="answer.txt",
    )
    pin = store.pin_artifact(
        actor_id=producer.actor_id,
        token=producer.token,
        project_id=value.project_id,
        card_id=work["card_id"],
        idempotency_key="restart-pin",
        kind="file_digest",
        ref="answer.txt",
        digest=hashlib.sha256(target.read_bytes()).hexdigest(),
    )
    store.revoke_actor(producer.actor_id)
    replacement = store.issue_actor(
        project_id=value.project_id, agent_name="producer", harness="opencode"
    )
    pin_retry = store.pin_artifact(
        actor_id=replacement.actor_id,
        token=replacement.token,
        project_id=value.project_id,
        card_id=work["card_id"],
        idempotency_key="restart-pin",
        kind="file_digest",
        ref="answer.txt",
        digest=hashlib.sha256(target.read_bytes()).hexdigest(),
    )
    assert pin_retry["event"].seq == pin["event"].seq

    first = store.verify_artifact(
        actor_id=verifier.actor_id,
        token=verifier.token,
        project_id=value.project_id,
        artifact_pin_id=pin["artifact_pin_id"],
        idempotency_key="restart-verify",
    )
    store.revoke_actor(verifier.actor_id)
    replacement_verifier = store.issue_actor(
        project_id=value.project_id,
        agent_name="verifier",
        harness="antigravity",
        actor_class="verifier",
        role="verifier",
    )
    monkeypatch.setattr(
        store,
        "verifier_environment",
        lambda _root: {
            "git_head": "changed-after-commit",
            "host_boot_id": "different",
            "mount_namespace": "mnt:[99]",
            "runtime_fingerprint": "different",
            "observed_at": 99,
        },
    )
    retried = store.verify_artifact(
        actor_id=replacement_verifier.actor_id,
        token=replacement_verifier.token,
        project_id=value.project_id,
        artifact_pin_id=pin["artifact_pin_id"],
        idempotency_key="restart-verify",
    )
    assert retried["event"].seq == first["event"].seq
    with store._connect(readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM verification_attempts").fetchone()[0] == 1


def test_lease_contest_preserves_claims_and_blocks_writer(tmp_path: Path) -> None:
    store, value, _operator, producer, waiter, _ = setup_store(tmp_path)
    first = store.claim_lease(
        actor_id=producer.actor_id,
        token=producer.token,
        project_id=value.project_id,
        resource_identity="workspace:main",
        idempotency_key="lease-one",
    )
    second = store.claim_lease(
        actor_id=waiter.actor_id,
        token=waiter.token,
        project_id=value.project_id,
        resource_identity="workspace:main",
        idempotency_key="lease-two",
    )
    assert first["lease_id"] == second["lease_id"]
    with store._connect(readonly=True) as conn:
        lease = conn.execute("SELECT * FROM leases").fetchone()
        claims = conn.execute("SELECT * FROM lease_claims ORDER BY claim_seq").fetchall()
    assert lease["status"] == "contested"
    assert len(claims) == 2


def test_broker_derived_retry_fields_do_not_break_idempotency(tmp_path: Path) -> None:
    store, value, operator, producer, waiter, verifier = setup_store(tmp_path)
    first_lease = store.claim_lease(
        actor_id=producer.actor_id,
        token=producer.token,
        project_id=value.project_id,
        resource_identity="workspace:retry",
        idempotency_key="lease-retry",
        ttl_ms=1234,
    )
    lease_retry = store.claim_lease(
        actor_id=producer.actor_id,
        token=producer.token,
        project_id=value.project_id,
        resource_identity="workspace:retry",
        idempotency_key="lease-retry",
        ttl_ms=1234,
    )
    assert lease_retry["event"].seq == first_lease["event"].seq

    _work, pin = create_file_work(store, value, operator, producer, waiter)
    resolution = store.verify_artifact(
        actor_id=verifier.actor_id,
        token=verifier.token,
        project_id=value.project_id,
        artifact_pin_id=pin["artifact_pin_id"],
        idempotency_key="attempt-resolution",
    )
    first_attempt = store.record_notification_attempt(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        notification_id=resolution["notification_id"],
        idempotency_key="attempt-retry",
        outcome="unknown",
        evidence={"reason_codes": ["test"]},
    )
    attempt_retry = store.record_notification_attempt(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        notification_id=resolution["notification_id"],
        idempotency_key="attempt-retry",
        outcome="unknown",
        evidence={"reason_codes": ["test"]},
    )
    assert attempt_retry.seq == first_attempt.seq

    checkpoint = store.create_checkpoint(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        idempotency_key="checkpoint-retry",
    )
    store.declare_state(
        actor_id=producer.actor_id,
        token=producer.token,
        project_id=value.project_id,
        declared_state="working",
        idempotency_key="after-checkpoint",
    )
    checkpoint_retry = store.create_checkpoint(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        idempotency_key="checkpoint-retry",
    )
    assert checkpoint_retry["event"].seq == checkpoint["event"].seq
    assert checkpoint_retry["root_hash"] == checkpoint["root_hash"]
    with store._connect(readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM lease_claims").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM notification_attempts").fetchone()[0] == 1


def test_hash_chain_checkpoint_and_rebuild_are_deterministic(tmp_path: Path) -> None:
    store, value, operator, producer, waiter, verifier = setup_store(tmp_path)
    _work, pin = create_file_work(store, value, operator, producer, waiter)
    store.verify_artifact(
        actor_id=verifier.actor_id,
        token=verifier.token,
        project_id=value.project_id,
        artifact_pin_id=pin["artifact_pin_id"],
        idempotency_key="verify-rebuild",
    )
    checkpoint = store.create_checkpoint(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        idempotency_key="checkpoint-1",
    )
    assert len(checkpoint["root_hash"]) == 64
    assert store.verify_hash_chains()["events"] == 5
    assert store.rebuild_derived() == {"rebuilt": True, "byte_identical": True}


def test_rebuild_survives_historical_actor_revocation(tmp_path: Path) -> None:
    store, value, operator, producer, waiter, _ = setup_store(tmp_path)
    work = store.create_work(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        idempotency_key="historical-work",
        title="Historical ownership",
        producer_actor_id=producer.actor_id,
        waiter_actor_id=waiter.actor_id,
        predicate_kind="digest_compare",
        predicate_ref="answer.txt",
    )
    store.cancel_work(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        card_id=work["card_id"],
        idempotency_key="historical-cancel",
    )
    store.revoke_actor(operator.actor_id)
    store.revoke_actor(producer.actor_id)
    store.revoke_actor(waiter.actor_id)
    replacement_producer = store.issue_actor(
        project_id=value.project_id, agent_name="producer", harness="opencode"
    )
    replacement_waiter = store.issue_actor(
        project_id=value.project_id, agent_name="waiter", harness="antigravity"
    )
    assert replacement_producer.context_lineage_id == producer.context_lineage_id
    assert replacement_waiter.context_lineage_id == waiter.context_lineage_id
    assert store.rebuild_derived() == {"rebuilt": True, "byte_identical": True}


def test_rebuild_mismatch_rolls_back_projection_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, value, operator, producer, waiter, _ = setup_store(tmp_path)
    store.create_work(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        idempotency_key="rollback-work",
        title="Original title",
        producer_actor_id=producer.actor_id,
        waiter_actor_id=waiter.actor_id,
        predicate_kind="digest_compare",
        predicate_ref="answer.txt",
    )
    before = store.derived_snapshot()
    original_apply = store._apply_event

    def corrupt_replay(conn, row):
        original_apply(conn, row)
        if row["kind"] == "work.created":
            conn.execute("UPDATE cards SET title='corrupted during replay'")

    monkeypatch.setattr(store, "_apply_event", corrupt_replay)
    with pytest.raises(TeamError, match="REBUILD_MISMATCH"):
        store.rebuild_derived()
    assert store.derived_snapshot() == before


def test_git_worktrees_share_project_id(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "file").write_text("x")
    subprocess.run(["git", "-C", str(repo), "add", "file"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
    worktree = tmp_path / "worktree"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "test-wt", str(worktree)], check=True)
    assert resolve_project_identity(repo).project_id == resolve_project_identity(worktree).project_id


def test_wal_read_only_reader_sees_committed_event(tmp_path: Path) -> None:
    store, value, operator, producer, waiter, _ = setup_store(tmp_path)
    reader = sqlite3.connect(f"file:{store.path}?mode=ro", uri=True)
    try:
        assert reader.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        store.create_work(
            actor_id=operator.actor_id,
            token=operator.token,
            project_id=value.project_id,
            idempotency_key="wal-visible",
            title="Visible",
            producer_actor_id=producer.actor_id,
            waiter_actor_id=waiter.actor_id,
            predicate_kind="digest_compare",
            predicate_ref="answer.txt",
        )
        assert reader.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
        assert reader.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        reader.close()


def test_multi_project_global_and_project_chains(tmp_path: Path) -> None:
    store, first, first_operator, first_producer, first_waiter, _ = setup_store(tmp_path)
    second = ProjectIdentity(
        "88888888-8888-4888-8888-888888888888",
        str(tmp_path / "second"),
        str(tmp_path / "second"),
        "second",
    )
    Path(second.root_dir).mkdir()
    store.register_project(second)
    second_operator = store.issue_actor(
        project_id=second.project_id,
        agent_name="operator",
        harness="cli",
        actor_class="operator",
        role="operator",
    )
    second_producer = store.issue_actor(
        project_id=second.project_id, agent_name="producer", harness="codex"
    )
    second_waiter = store.issue_actor(
        project_id=second.project_id, agent_name="waiter", harness="claude"
    )
    for value, operator, producer, waiter, key in (
        (first, first_operator, first_producer, first_waiter, "first-chain"),
        (second, second_operator, second_producer, second_waiter, "second-chain"),
    ):
        store.create_work(
            actor_id=operator.actor_id,
            token=operator.token,
            project_id=value.project_id,
            idempotency_key=key,
            title=key,
            producer_actor_id=producer.actor_id,
            waiter_actor_id=waiter.actor_id,
            predicate_kind="digest_compare",
            predicate_ref="answer.txt",
        )
    verified = store.verify_hash_chains()
    assert verified["events"] == 2
    assert set(verified["project_heads"]) == {first.project_id, second.project_id}


def test_boundary_allowlist_relationship_and_stale_origin_fail_loudly(
    tmp_path: Path,
) -> None:
    store, value, operator, producer, waiter, _ = setup_store(tmp_path)
    with pytest.raises(TeamError, match="BOUNDARY_EVIDENCE_MISMATCH"):
        store.create_work(
            actor_id=operator.actor_id,
            token=operator.token,
            project_id=value.project_id,
            idempotency_key="bad-boundary",
            title="Too broad",
            producer_actor_id=producer.actor_id,
            waiter_actor_id=waiter.actor_id,
            predicate_kind="digest_compare",
            predicate_ref="answer.txt",
            evidence_scope="corpus_wide",
            execution_boundary="interactive_hot_path",
        )
    with pytest.raises(TeamError, match="PREDICATE_NOT_ALLOWLISTED"):
        store.create_work(
            actor_id=operator.actor_id,
            token=operator.token,
            project_id=value.project_id,
            idempotency_key="bad-predicate",
            title="Shell",
            producer_actor_id=producer.actor_id,
            waiter_actor_id=waiter.actor_id,
            predicate_kind="supervisor_test",
            predicate_ref="pytest",
            executable="rm -rf /",
        )
    with pytest.raises(TeamError, match="PREDICATE_NOT_ALLOWLISTED"):
        store.create_work(
            actor_id=operator.actor_id,
            token=operator.token,
            project_id=value.project_id,
            idempotency_key="escaping-predicate",
            title="Escape",
            producer_actor_id=producer.actor_id,
            waiter_actor_id=waiter.actor_id,
            predicate_kind="digest_compare",
            predicate_ref="../outside.txt",
        )
    work = store.create_work(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        idempotency_key="stale-work",
        title="Stale",
        producer_actor_id=producer.actor_id,
        waiter_actor_id=waiter.actor_id,
        predicate_kind="digest_compare",
        predicate_ref="answer.txt",
    )
    with pytest.raises(TeamError, match="RELATIONSHIP_MISMATCH"):
        store.pin_artifact(
            actor_id=producer.actor_id,
            token=producer.token,
            project_id=value.project_id,
            card_id=work["card_id"],
            idempotency_key="wrong-ref",
            kind="file_digest",
            ref="different.txt",
            digest="0" * 64,
        )
    with pytest.raises(TeamError, match="STALE_ORIGIN"):
        store.pin_artifact(
            actor_id=producer.actor_id,
            token=producer.token,
            project_id=value.project_id,
            card_id=work["card_id"],
            idempotency_key="stale-pin",
            kind="file_digest",
            ref="answer.txt",
            digest="0" * 64,
            expected_origin_seq=999,
        )


def test_reopen_creates_a_new_logical_notification(tmp_path: Path) -> None:
    store, value, operator, producer, waiter, verifier = setup_store(tmp_path)
    work, pin = create_file_work(store, value, operator, producer, waiter)
    first = store.verify_artifact(
        actor_id=verifier.actor_id,
        token=verifier.token,
        project_id=value.project_id,
        artifact_pin_id=pin["artifact_pin_id"],
        idempotency_key="verify-first",
    )
    store.consume_notification(
        actor_id=waiter.actor_id,
        token=waiter.token,
        project_id=value.project_id,
        logical_id=first["logical_id"],
        idempotency_key="consume-first",
    )
    store.reopen_work(
        actor_id=waiter.actor_id,
        token=waiter.token,
        project_id=value.project_id,
        card_id=work["card_id"],
        idempotency_key="reopen-first",
    )
    target = Path(value.root_dir) / "answer.txt"
    pin2 = store.pin_artifact(
        actor_id=producer.actor_id,
        token=producer.token,
        project_id=value.project_id,
        card_id=work["card_id"],
        idempotency_key="pin-second",
        kind="file_digest",
        ref="answer.txt",
        digest=hashlib.sha256(target.read_bytes()).hexdigest(),
    )
    second = store.verify_artifact(
        actor_id=verifier.actor_id,
        token=verifier.token,
        project_id=value.project_id,
        artifact_pin_id=pin2["artifact_pin_id"],
        idempotency_key="verify-second",
    )
    assert first["logical_id"] != second["logical_id"]


def test_crash_dispatch_surfaces_for_reconciliation(tmp_path: Path) -> None:
    store, value, operator, producer, waiter, verifier = setup_store(tmp_path)
    _work, pin = create_file_work(store, value, operator, producer, waiter)
    store.verify_artifact(
        actor_id=verifier.actor_id,
        token=verifier.token,
        project_id=value.project_id,
        artifact_pin_id=pin["artifact_pin_id"],
        idempotency_key="verify-crash",
    )
    with store._connect(readonly=True) as conn:
        nid = conn.execute("SELECT id FROM notifications").fetchone()["id"]
    store.transition_notification(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        notification_id=nid,
        state="dispatching",
        idempotency_key="crash-begin",
        evidence={},
    )
    stale = store.stale_dispatching_notifications(timeout_ms=-1)
    assert any(r["notification_id"] == nid for r in stale)
    assert nid not in {q["id"] for q in store.queued_notifications()}
    store.transition_notification(
        actor_id=operator.actor_id,
        token=operator.token,
        project_id=value.project_id,
        notification_id=nid,
        state="ambiguous",
        idempotency_key="reconcile-crash",
        evidence={},
    )
    with store._connect(readonly=True) as conn:
        state = conn.execute(
            "SELECT state FROM notifications WHERE id=?", (nid,)
        ).fetchone()["state"]
    assert state == "ambiguous"
    assert not store.stale_dispatching_notifications(timeout_ms=-1)


def test_claim_on_contested_lease_requires_resolution(tmp_path: Path) -> None:
    store, value, operator, producer, waiter, _ = setup_store(tmp_path)
    store.claim_lease(
        actor_id=producer.actor_id,
        token=producer.token,
        project_id=value.project_id,
        resource_identity="workspace:main",
        idempotency_key="lease-one",
    )
    store.claim_lease(
        actor_id=waiter.actor_id,
        token=waiter.token,
        project_id=value.project_id,
        resource_identity="workspace:main",
        idempotency_key="lease-two",
    )
    with pytest.raises(TeamError, match="INVALID_TRANSITION"):
        store.claim_lease(
            actor_id=producer.actor_id,
            token=producer.token,
            project_id=value.project_id,
            resource_identity="workspace:main",
            idempotency_key="lease-three",
        )
