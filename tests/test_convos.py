import json
from pathlib import Path

import pytest

from hero_code import cli, convos, mcp_server
from hero_code.state import StateStore


def _seed(monkeypatch, tmp_path: Path, count: int = 12) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    StateStore(tmp_path / "state").create("alice", "codex", tmp_path)
    convos.create_convo("alice", "bob", budget=count + 20)
    for index in range(1, count + 1):
        sender, peer = ("alice", "bob") if index % 2 else ("bob", "alice")
        convos.write_message(sender, peer, f"message {index}")


def test_message_id_cursor_migrates_legacy_timestamp(monkeypatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path, 4)
    messages = convos.list_messages("alice", "bob")
    path = convos.convo_dir("alice", "bob") / "cursors.json"
    path.write_text(json.dumps({"alice": messages[1].timestamp, "bob": ""}))

    assert convos.read_cursor("alice", "bob") == 2
    migrated = json.loads(path.read_text())
    assert migrated["version"] == 2
    assert migrated["read_through"] == {"alice": 2, "bob": 0}
    assert migrated["alice"] == messages[1].timestamp
    assert migrated["bob"] == ""


def test_v2_cursor_accepts_updates_from_a_still_running_legacy_process(
    monkeypatch, tmp_path: Path
) -> None:
    _seed(monkeypatch, tmp_path, 4)
    messages = convos.list_messages("alice", "bob")
    convos.set_cursor("alice", "bob", 2)
    path = convos.convo_dir("alice", "bob") / "cursors.json"
    data = json.loads(path.read_text())
    # Old code writes a newer top-level timestamp and does not know about
    # read_through. The v2 reader reconciles it rather than losing the update.
    data["alice"] = messages[3].timestamp
    path.write_text(json.dumps(data))

    assert convos.read_cursor("alice", "bob") == 4


def test_checkpoint_and_archive_paging(monkeypatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path, 12)
    checkpoint = convos.compact_convo(
        "alice",
        "bob",
        summary="Alice and Bob agreed on a durable checkpoint for the first twelve messages.",
        open_threads=["Validate the bounded read path."],
        author="alice",
    )
    assert checkpoint.through_msg_id == 12

    for index in range(13, 24):
        sender, peer = ("alice", "bob") if index % 2 else ("bob", "alice")
        convos.write_message(sender, peer, f"message {index}")

    page = convos.message_page("alice", "bob", before_msg_id=16, limit=3)
    assert [message.msg_id for message in page] == [13, 14, 15]


def test_conversation_is_unlimited_and_extend_only_checkpoints(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    convos.create_convo("alice", "bob", budget=1)
    for index in range(25):
        convos.write_message("alice", "bob", f"message {index}")
    meta = convos.get_meta("alice", "bob")
    assert meta["unlimited"] is True
    assert meta["frozen"] is False
    assert meta["budget_remaining"] == convos.ROLLING_UNLIMITED_BUDGET

    # Legacy refill arguments are accepted but never gate continued sends.
    meta = convos.extend_budget(
        "alice", "bob", -100, require_checkpoint=True, author="alice"
    )
    assert "checkpoint" not in meta
    meta = convos.extend_budget(
        "alice",
        "bob",
        5,
        summary="The agents exchanged initial context and agreed to continue the investigation.",
        open_threads=["Identify the underlying failure."],
        author="alice",
        require_checkpoint=True,
    )
    assert meta["checkpoint"]["through_msg_id"] == 25


def test_migrate_all_unlimited_thaws_legacy_metadata(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    convos.create_convo("alice", "bob")
    path = convos.convo_dir("alice", "bob") / "meta.json"
    meta = json.loads(path.read_text())
    meta.update(
        {
            "unlimited": False,
            "budget_initial": 10,
            "budget_remaining": 0,
            "frozen": True,
        }
    )
    path.write_text(json.dumps(meta))

    assert convos.migrate_all_unlimited() == 1
    migrated = json.loads(path.read_text())
    assert migrated["unlimited"] is True
    assert migrated["frozen"] is False
    assert migrated["budget_remaining"] == convos.ROLLING_UNLIMITED_BUDGET


def test_mcp_read_is_bounded_and_reports_omitted_unread(monkeypatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path, 12)
    monkeypatch.setenv("HC_AGENT_NAME", "alice")

    payload = mcp_server.convo_read("bob", limit=3)

    assert [item["msg_id"] for item in payload["messages"]] == [2, 4, 6]
    assert payload["older_available"] is True
    assert payload["history_before_msg_id"] == 2
    assert payload["unread_before_read"] == 6
    assert payload["remaining_unread"] == 3
    assert payload["unread_omitted"] == 3
    assert payload["checkpoint"] is None
    assert convos.read_cursor("alice", "bob") == 6

    second = mcp_server.convo_read("bob", limit=3)
    assert [item["msg_id"] for item in second["messages"]] == [8, 10, 12]
    assert second["remaining_unread"] == 0
    assert convos.read_cursor("alice", "bob") == 12

    empty = mcp_server.convo_read("bob", limit=3)
    assert empty["messages"] == []
    assert empty["unread_before_read"] == 0
    assert convos.read_cursor("alice", "bob") == 12

    history = mcp_server.convo_history("bob", before_msg_id=10, limit=3)
    assert [item["msg_id"] for item in history["messages"]] == [7, 8, 9]
    assert convos.read_cursor("alice", "bob") == 12


def test_mcp_read_checkpoint_is_explicit(monkeypatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path, 4)
    convos.compact_convo(
        "alice",
        "bob",
        summary="Alice and Bob agreed on a durable checkpoint before continuing.",
        author="alice",
    )
    convos.write_message("bob", "alice", "new decision")
    monkeypatch.setenv("HC_AGENT_NAME", "alice")

    default = mcp_server.convo_read("bob")
    assert default["checkpoint"] is None
    assert default["checkpoint_available"] is True

    with_context = mcp_server.convo_read("bob", include_checkpoint=True)
    assert with_context["messages"] == []
    assert "durable checkpoint" in with_context["checkpoint"]["summary"]


def test_mcp_read_stops_at_character_budget_without_losing_unread(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    convos.create_convo("alice", "bob", budget=10)
    convos.write_message("bob", "alice", "a" * 3000)
    convos.write_message("bob", "alice", "b" * 3000)
    monkeypatch.setenv("HC_AGENT_NAME", "alice")
    StateStore(tmp_path / "state").create("alice", "codex", tmp_path)

    first = mcp_server.convo_read("bob", max_chars=5000)

    assert [item["msg_id"] for item in first["messages"]] == [1]
    assert first["returned_chars"] == len(first["messages"][0]["body"])
    assert first["remaining_unread"] == 1
    assert convos.read_cursor("alice", "bob") == 1

    second = mcp_server.convo_read("bob", max_chars=5000)
    assert [item["msg_id"] for item in second["messages"]] == [2]
    assert convos.read_cursor("alice", "bob") == 2


def test_convo_messages_reject_oversized_inline_payloads(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    convos.create_convo("alice", "bob", budget=10)

    with pytest.raises(convos.ConvoError, match="searchable repository Markdown"):
        convos.write_message(
            "alice",
            "bob",
            "x" * (convos.MAX_INLINE_MESSAGE_CHARS + 1),
        )
    meta = convos.get_meta("alice", "bob")
    assert meta["msg_counter"] == 0
    assert meta["unlimited"] is True


def test_convo_start_rejects_oversize_before_creating_state(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "alice")
    StateStore(tmp_path / "state").create("alice", "codex", tmp_path)

    with pytest.raises(convos.ConvoError, match="searchable repository Markdown"):
        mcp_server.convo_start(
            "bob",
            "x" * (convos.MAX_INLINE_MESSAGE_CHARS + 1),
        )

    assert not convos.convo_dir("alice", "bob").exists()


def test_mcp_conversation_reports_unlimited_and_never_requires_extend(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "alice")
    StateStore(tmp_path / "state").create("alice", "codex", tmp_path)

    started = mcp_server.convo_start("bob", "opening", budget=1)
    assert started["unlimited"] is True
    for index in range(20):
        sent = mcp_server.convo_send("bob", f"follow-up {index}")
        assert sent["sent"] is True
        assert "budget_remaining_after" not in sent

    extended = mcp_server.convo_extend("bob", rounds=0)
    assert extended == {
        "convo_id": "alice--bob",
        "unlimited": True,
        "checkpoint": None,
    }


def test_mcp_inbox_groups_by_conversation(monkeypatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path, 4)
    monkeypatch.setenv("HC_AGENT_NAME", "alice")

    inbox = mcp_server.convo_inbox()

    assert len(inbox) == 1
    assert inbox[0]["peer"] == "bob"
    assert inbox[0]["unread_count"] == 2
    assert inbox[0]["latest_unread"]["msg_id"] == 4


def test_read_limit_is_bounded(monkeypatch, tmp_path: Path) -> None:
    _seed(monkeypatch, tmp_path, 1)
    with pytest.raises(convos.ConvoError, match="between 1 and 50"):
        convos.message_page("alice", "bob", limit=51)


def test_cli_compact_and_legacy_extend(monkeypatch, tmp_path, capsys) -> None:
    _seed(monkeypatch, tmp_path, 2)

    assert cli.main(
        [
            "convo",
            "compact",
            "alice",
            "bob",
            "--summary",
            "Alice and Bob preserved the first two messages as durable context.",
            "--open-thread",
            "Continue only if new evidence arrives.",
        ]
    ) == 0
    assert convos.get_checkpoint("alice", "bob").through_msg_id == 2

    convos.write_message("alice", "bob", "message 3")
    assert cli.main(["convo", "extend", "alice", "bob", "--rounds", "2"]) == 0
    captured = capsys.readouterr()
    assert "already unlimited" in captured.out
    assert captured.err == ""
    assert convos.get_checkpoint("alice", "bob").through_msg_id == 2
