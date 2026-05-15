from pathlib import Path

import pytest

from hero_code import cli
from hero_code.state import StateStore


class FakeScreen:
    def __init__(self, keys):
        self.keys = list(keys)
        self.output = []

    def erase(self):
        pass

    def addstr(self, y, x, text):
        self.output.append((y, x, text))

    def addnstr(self, y, x, text, n, attr):
        self.output.append((y, x, text[:n], attr))

    def getch(self):
        return self.keys.pop(0)


def test_bare_identifier_creates_default_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    created: list[tuple[str, str]] = []

    def fake_create(session, command):
        created.append((session.name, command))

    monkeypatch.setattr(cli.tmux, "create_session", fake_create)

    assert cli.main(["dave"]) == 0

    sessions = StateStore(tmp_path / "state").all()
    assert sessions[0].name == "dave"
    assert sessions[0].harness == "codex"
    assert created[0][0] == "dave"
    assert "HC_AGENT_NAME=dave" in created[0][1]
    assert "HC_AGENT_NUMBER=1" in created[0][1]


def test_resume_flag_is_passed_to_new_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    commands = []

    def fake_create(session, command):
        commands.append(command)

    monkeypatch.setattr(cli.tmux, "create_session", fake_create)

    assert cli.main(["dave", "--codex", "--resume", "--prompt", "continue"]) == 0

    assert "resume --last" in commands[0]
    assert "continue" in commands[0]


def test_shell_flag_creates_tracked_shell_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("SHELL", "/bin/bash")
    created = []

    def fake_create(session, command):
        created.append((session, command))

    monkeypatch.setattr(cli.tmux, "create_session", fake_create)

    assert cli.main(["dave", "--shell"]) == 0

    session = StateStore(tmp_path / "state").resolve("dave")
    assert session.harness == "shell"
    assert created[0][0].harness == "shell"
    assert "HC_AGENT_HARNESS=shell" in created[0][1]
    assert "/bin/bash -l" in created[0][1]


def test_shell_rejects_prompt_on_create(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))

    assert cli.main(["dave", "--shell", "--prompt", "hello"]) == 1
    assert StateStore(tmp_path / "state").all() == []


def test_save_and_restore_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    created = []

    monkeypatch.setattr(cli.tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: created.append((session, command)))

    store = StateStore(tmp_path / "state")
    session = store.create("dave", "shell", tmp_path)
    store.update_status("dave", "working")

    assert cli.main(["save"]) == 0
    store.clear()
    assert cli.main(["restore"]) == 0

    restored = StateStore(tmp_path / "state").resolve("dave")
    assert restored.number == session.number
    assert restored.status == "working"
    assert created[0][0].name == "dave"
    assert "HC_AGENT_HARNESS=shell" in created[0][1]
    assert not StateStore(tmp_path / "state").has_snapshot()


def test_ls_prompts_to_restore_pending_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    created = []

    store = StateStore(tmp_path / "state")
    store.create("dave", "shell", tmp_path)
    store.save_snapshot()
    store.clear()

    monkeypatch.setattr(cli.tmux, "has_session", lambda tmux_session: False)
    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: created.append((session, command)))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(cli.tmux, "status", lambda session: type("S", (), {"label": "running"})())

    assert cli.main(["ls"]) == 0

    assert StateStore(tmp_path / "state").resolve("dave").harness == "shell"
    assert created[0][0].name == "dave"
    assert not StateStore(tmp_path / "state").has_snapshot()


def test_ls_does_not_prompt_non_interactively(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "shell", tmp_path)
    store.save_snapshot()
    store.clear()

    monkeypatch.setattr(cli.tmux, "has_session", lambda tmux_session: False)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)

    assert cli.main(["ls"]) == 0
    assert StateStore(tmp_path / "state").all() == []
    assert StateStore(tmp_path / "state").has_snapshot()


def test_existing_identifier_joins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    session = store.create("dave", "codex", tmp_path)
    joined = []

    monkeypatch.setattr(cli.tmux, "has_session", lambda name: True)
    monkeypatch.setattr(cli.tmux, "attach", lambda session: joined.append(session.name))

    assert cli.main(["dave"]) == 0
    assert joined == [session.name]


def test_status_command_updates_blurb(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)

    assert cli.main(["status", "dave", "fixing", "tests"]) == 0

    assert StateStore(tmp_path / "state").resolve("dave").status == "fixing tests"


def test_cleanup_kills_and_removes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    killed = []

    monkeypatch.setattr(cli.tmux, "kill", lambda session: killed.append(session.name))

    assert cli.main(["cleanup", "dave"]) == 0
    assert killed == ["dave"]
    assert StateStore(tmp_path / "state").all() == []


def test_rename_updates_state_and_tmux(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    renamed = []

    def fake_rename(old_session, new_session):
        renamed.append((old_session.tmux_session, new_session.tmux_session))

    monkeypatch.setattr(cli.tmux, "rename", fake_rename)

    assert cli.main(["rename", "1", "chelsea"]) == 0

    session = StateStore(tmp_path / "state").resolve("chelsea")
    assert session.number == 1
    assert renamed == [("hc_1_dave", "hc_1_chelsea")]


def test_command_center_renders_session_without_name_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    screen = FakeScreen([ord("q")])

    monkeypatch.setattr(cli.tmux, "status", lambda session: type("S", (), {"label": "running"})())
    monkeypatch.setattr(cli.tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(cli.curses, "COLS", 120, raising=False)

    assert cli.command_center(screen, store) == 0
    assert any("dave" in item[2] for item in screen.output if len(item) >= 3)


def test_ls_prunes_missing_sessions_and_recycles_number(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("stale", "codex", tmp_path)
    created = []

    monkeypatch.setattr(cli.tmux, "has_session", lambda tmux_session: False)
    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: created.append(session))

    assert cli.main(["fresh"]) == 0

    assert created[0].number == 1
    assert StateStore(tmp_path / "state").resolve("fresh").number == 1
