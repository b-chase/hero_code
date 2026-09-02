from pathlib import Path

import pytest

from hero_code import identity


def test_profile_is_keyed_and_duplicate_write_is_noop(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))

    first = identity.remember("alice", "role", "Owns Hero Code continuity")
    second = identity.remember("alice", "role", "Owns Hero Code continuity")

    assert first["changed"] is True
    assert second["changed"] is False
    assert identity.load_profile("alice") == {"role": "Owns Hero Code continuity"}
    assert (identity.identity_dir("alice") / "profile.json").stat().st_mode & 0o777 == 0o600


def test_capsule_is_replace_only(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    identity.checkpoint(
        "alice",
        objective="Implement the first continuity milestone.",
        decisions=["Use global name-keyed identity."],
        next_step="Run tests.",
        cwd=str(tmp_path),
        harness="codex",
        session_id="one",
    )
    identity.checkpoint(
        "alice",
        objective="Verify and release the continuity milestone.",
        decisions=["Keep raw snapshots separate."],
        cwd=str(tmp_path),
        harness="claude",
        session_id="two",
    )

    capsule = identity.load_capsule("alice")
    assert capsule["objective"].startswith("Verify and release")
    assert capsule["decisions"] == ["Keep raw snapshots separate."]


def test_raw_snapshot_only_surfaces_on_continuity_gap(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    identity.save_raw_snapshot(
        "alice",
        compact_summary="Raw summary from the old Codex conversation.",
        session_id="old-session",
        harness="codex",
        cwd=str(tmp_path),
    )

    same = identity.context(
        "alice", current_session_id="old-session", current_harness="codex"
    )
    changed = identity.context(
        "alice", current_session_id="new-session", current_harness="claude"
    )
    assert same.raw_snapshot is None
    assert changed.raw_snapshot["summary"].startswith("Raw summary")


def test_snapshot_retention_is_bounded(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    for index in range(12):
        identity.save_raw_snapshot("alice", compact_summary=f"summary {index}")
    assert len(identity.list_snapshots("alice")) == identity.MAX_SNAPSHOTS


def test_rename_refuses_existing_destination(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    identity.remember("alice", "role", "source")
    identity.remember("carol", "role", "destination")

    with pytest.raises(identity.IdentityConflict):
        identity.rename("alice", "carol")
    assert identity.load_profile("alice")["role"] == "source"
    assert identity.load_profile("carol")["role"] == "destination"
