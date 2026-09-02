from pathlib import Path
from dataclasses import replace

import pytest

from hero_code.models import Session
from hero_code.state import (
    DuplicateName,
    HOME_SESSION_NUMBER,
    NotFound,
    StateError,
    StateStore,
    default_focus,
    family_id_for_directory,
    session_focus_preview,
)


def test_create_assigns_monotonic_numbers_and_resolves(tmp_path: Path) -> None:
    store = StateStore(tmp_path)

    dave = store.create("dave", "codex", tmp_path)
    darryl = store.create("darryl", "claude", tmp_path)

    assert dave.number == 2
    assert darryl.number == 3
    assert dave.family_id == ""
    assert dave.parent_session == ""
    assert not dave.ephemeral
    assert dave.status == "Starting: establish the task → set a concrete focus byline."
    assert store.resolve("dave").number == 2
    assert store.resolve("3").name == "darryl"


def test_create_inherits_family_from_parent(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    parent = store.create("parent", "codex", tmp_path, family=True)

    child = store.create(
        "child",
        "codex",
        tmp_path / "nested",
        parent_session="parent",
        ephemeral=True,
        family=True,
    )

    assert child.parent_session == "parent"
    assert child.family_id == parent.family_id
    assert child.ephemeral


def test_ephemeral_requires_family(tmp_path: Path) -> None:
    store = StateStore(tmp_path)

    with pytest.raises(StateError, match="ephemeral"):
        store.create("child", "codex", tmp_path, ephemeral=True)


def test_family_session_gets_directory_family_id(tmp_path: Path) -> None:
    store = StateStore(tmp_path)

    session = store.create("dave", "codex", tmp_path, family=True)

    assert session.family_id == family_id_for_directory(tmp_path)


def test_legacy_session_records_default_lineage_fields(tmp_path: Path) -> None:
    session = Session.from_dict(
        {
            "number": 1,
            "name": "dave",
            "harness": "codex",
            "directory": str(tmp_path.resolve()),
            "tmux_session": "hc_1_dave",
        }
    )

    assert session.family_id == ""
    assert session.parent_session == ""
    assert not session.ephemeral
    assert not session.yolo


def test_opencode_snapshot_retains_provider_model_and_session_id(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state")
    session = store.create(
        "dave", "opencode", tmp_path,
        provider="openrouter", model="deepseek/deepseek-v4-pro", yolo=True,
    )
    store.upsert(replace(session, resume_id="ses_snapshot"))

    store.save_snapshot("opencode")
    [loaded] = store.load_snapshot("opencode")

    assert (loaded.provider, loaded.model) == (
        "openrouter", "deepseek/deepseek-v4-pro"
    )
    assert loaded.resume_id == "ses_snapshot"
    assert loaded.yolo is True


def test_create_reserves_number_one_for_home_and_recycles_from_two(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.create("dave", "codex", tmp_path)
    store.create("darryl", "claude", tmp_path)
    store.delete("2")

    chelsea = store.create("chelsea", "codex", tmp_path)

    assert chelsea.number == 2
    assert chelsea.tmux_session == "hc_2_chelsea"


def test_home_is_the_only_session_that_can_claim_number_one(tmp_path: Path) -> None:
    store = StateStore(tmp_path)

    home = store.create("home", "shell", tmp_path)

    assert home.number == HOME_SESSION_NUMBER
    assert home.tmux_session == "hc_1_home"
    assert home.status == "Home shell: ready for regular terminal work."
    with pytest.raises(StateError, match="shell harness"):
        StateStore(tmp_path / "other").create("home", "codex", tmp_path)


def test_default_focus_distinguishes_unowned_shells() -> None:
    assert default_focus("scratch", "shell") == (
        "Shell: ready for terminal work; update focus when it takes ownership."
    )


def test_session_focus_preview_uses_placeholder_for_legacy_blank_status(tmp_path: Path) -> None:
    session = StateStore(tmp_path).create("dave", "codex", tmp_path)
    legacy = Session.from_dict({**session.to_dict(), "status": "  "})

    assert session_focus_preview(legacy) == (
        "Starting: establish the task → set a concrete focus byline."
    )


def test_session_focus_preview_flags_legacy_terse_status(tmp_path: Path) -> None:
    session = StateStore(tmp_path).create("dave", "codex", tmp_path)
    legacy = Session.from_dict({**session.to_dict(), "status": "done"})

    assert session_focus_preview(legacy) == (
        "Focus needs detail: name current work → next checkpoint."
    )


def test_duplicate_name_is_rejected(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.create("dave", "codex", tmp_path)

    with pytest.raises(DuplicateName):
        store.create("dave", "claude", tmp_path)


def test_update_and_delete(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.create("dave", "codex", tmp_path)

    updated = store.update_status(
        "dave", "Working: read tests → add focused coverage"
    )
    deleted = store.delete(updated.number)

    assert updated.status == "Working: read tests → add focused coverage"
    assert deleted.name == "dave"
    with pytest.raises(NotFound):
        store.resolve("dave")


def test_update_status_normalizes_and_enforces_focus_byline(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.create("dave", "codex", tmp_path)

    updated = store.update_status(
        "dave", "  Working:  inspect restore behavior\n→ add regression coverage  "
    )

    assert updated.status == "Working: inspect restore behavior → add regression coverage"
    with pytest.raises(StateError, match="at least"):
        store.update_status("dave", "working")
    with pytest.raises(StateError, match="at most"):
        store.update_status("dave", "x" * 161)


def test_rename_updates_name_and_tmux_session(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    original = store.create("dave", "codex", tmp_path)

    old_session, new_session = store.rename(original.number, "chelsea")

    assert old_session.name == "dave"
    assert new_session.number == original.number
    assert new_session.name == "chelsea"
    assert new_session.tmux_session == "hc_2_chelsea"
    assert store.resolve("chelsea").number == original.number
    with pytest.raises(NotFound):
        store.resolve("dave")


def test_rename_rejects_duplicate_name(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.create("dave", "codex", tmp_path)
    store.create("chelsea", "claude", tmp_path)

    with pytest.raises(DuplicateName):
        store.rename("dave", "chelsea")


def test_prune_removes_sessions_not_kept(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.create("dave", "codex", tmp_path)
    store.create("darryl", "claude", tmp_path)

    removed = store.prune(lambda session: session.name == "darryl")

    assert [session.name for session in removed] == ["dave"]
    assert [session.name for session in store.all()] == ["darryl"]


def test_snapshot_round_trip(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.create("dave", "shell", tmp_path)
    path = store.save_snapshot()

    store.clear()
    sessions = store.load_snapshot()

    assert path.exists()
    assert sessions[0].name == "dave"
    assert sessions[0].harness == "shell"


def test_archive_snapshot_moves_pending_manifest(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.create("dave", "shell", tmp_path)
    path = store.save_snapshot()

    archived = store.archive_snapshot()

    assert archived is not None
    assert archived.exists()
    assert not path.exists()
    assert archived.parent.name == "archive"


def test_history_for_directory_combines_lifecycle_ledger_and_snapshots(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state")
    project = tmp_path / "project"
    project.mkdir()
    dave = store.create("dave", "codex", project)
    store.record_history(dave, "started")
    store.save_snapshot("before-cleanup")
    store.delete("dave")
    store.record_history(dave, "stopped")

    history = store.history_for_directory(project)

    assert len(history) == 1
    item = history[0]
    assert item.name == "dave"
    assert item.harness == "codex"
    assert item.observations >= 3
    assert not item.active_now


def test_upsert_restores_session_number(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    session = store.create("dave", "shell", tmp_path)
    store.clear()

    restored = store.upsert(session)

    assert restored.number == 2
    assert store.resolve("2").name == "dave"
