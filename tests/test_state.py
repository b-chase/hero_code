from pathlib import Path

import pytest

from hero_code.state import DuplicateName, NotFound, StateStore


def test_create_assigns_monotonic_numbers_and_resolves(tmp_path: Path) -> None:
    store = StateStore(tmp_path)

    dave = store.create("dave", "codex", tmp_path)
    darryl = store.create("darryl", "claude", tmp_path)

    assert dave.number == 1
    assert darryl.number == 2
    assert store.resolve("dave").number == 1
    assert store.resolve("2").name == "darryl"


def test_create_recycles_lowest_available_number(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.create("dave", "codex", tmp_path)
    store.create("darryl", "claude", tmp_path)
    store.delete("1")

    chelsea = store.create("chelsea", "codex", tmp_path)

    assert chelsea.number == 1
    assert chelsea.tmux_session == "hc_1_chelsea"


def test_duplicate_name_is_rejected(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.create("dave", "codex", tmp_path)

    with pytest.raises(DuplicateName):
        store.create("dave", "claude", tmp_path)


def test_update_and_delete(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.create("dave", "codex", tmp_path)

    updated = store.update_status("dave", "reading tests")
    deleted = store.delete(updated.number)

    assert updated.status == "reading tests"
    assert deleted.name == "dave"
    with pytest.raises(NotFound):
        store.resolve("dave")


def test_rename_updates_name_and_tmux_session(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    original = store.create("dave", "codex", tmp_path)

    old_session, new_session = store.rename(original.number, "chelsea")

    assert old_session.name == "dave"
    assert new_session.number == original.number
    assert new_session.name == "chelsea"
    assert new_session.tmux_session == "hc_1_chelsea"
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


def test_upsert_restores_session_number(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    session = store.create("dave", "shell", tmp_path)
    store.clear()

    restored = store.upsert(session)

    assert restored.number == 1
    assert store.resolve("1").name == "dave"
