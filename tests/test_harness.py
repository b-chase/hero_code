from pathlib import Path

import pytest

from hero_code.harness import (
    HarnessError,
    agent_command,
    parse_harness,
    shell_command,
    shell_command_with_env,
)
from hero_code.state import StateStore


def make_session(tmp_path: Path, harness: str = "codex"):
    return StateStore(tmp_path / "state").create("dave", harness, tmp_path)


def test_codex_yolo_and_prompt(tmp_path: Path) -> None:
    session = make_session(tmp_path, "codex")

    cmd = agent_command(session, prompt="hello there", yolo=True)

    assert cmd == [
        "codex",
        "--cd",
        str(tmp_path.resolve()),
        "--dangerously-bypass-approvals-and-sandbox",
        "hello there",
    ]


def test_codex_resume_uses_last_for_workspace(tmp_path: Path) -> None:
    session = make_session(tmp_path, "codex")

    cmd = agent_command(session, prompt="continue this", resume=True)

    assert cmd == [
        "codex",
        "resume",
        "--last",
        "--cd",
        str(tmp_path.resolve()),
        "continue this",
    ]


def test_claude_yolo_and_prompt(tmp_path: Path) -> None:
    session = make_session(tmp_path, "claude")

    cmd = agent_command(session, prompt="hello", yolo=True)

    assert cmd == [
        "claude",
        "--name",
        "dave",
        "--dangerously-skip-permissions",
        "hello",
    ]


def test_claude_resume_uses_continue(tmp_path: Path) -> None:
    session = make_session(tmp_path, "claude")

    cmd = agent_command(session, resume=True)

    assert cmd == ["claude", "--name", "dave", "--continue"]


def test_opencode_yolo_is_explicitly_unsupported(tmp_path: Path) -> None:
    session = make_session(tmp_path, "opencode")

    with pytest.raises(HarnessError, match="opencode"):
        agent_command(session, yolo=True)


def test_opencode_resume_uses_continue(tmp_path: Path) -> None:
    session = make_session(tmp_path, "opencode")

    cmd = agent_command(session, prompt="go", resume=True)

    assert cmd == ["opencode", str(tmp_path.resolve()), "--continue", "--prompt", "go"]


def test_shell_uses_login_shell(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHELL", "/bin/zsh")
    session = make_session(tmp_path, "shell")

    cmd = agent_command(session)

    assert cmd == ["/bin/zsh", "-l"]


def test_shell_rejects_agent_only_flags(tmp_path: Path) -> None:
    session = make_session(tmp_path, "shell")

    with pytest.raises(HarnessError, match="--prompt"):
        agent_command(session, prompt="hello")
    with pytest.raises(HarnessError, match="--resume"):
        agent_command(session, resume=True)
    with pytest.raises(HarnessError, match="--yolo"):
        agent_command(session, yolo=True)


def test_shell_command_quotes_prompt(tmp_path: Path) -> None:
    session = make_session(tmp_path, "codex")

    command = shell_command(agent_command(session, prompt="hello there"))

    assert "'hello there'" in command


def test_shell_command_with_env_exposes_agent_identity(tmp_path: Path) -> None:
    session = make_session(tmp_path, "codex")

    command = shell_command_with_env(session, agent_command(session))

    assert "HC_AGENT_NAME=dave" in command
    assert "HC_AGENT_NUMBER=1" in command
    assert "HC_AGENT_HARNESS=codex" in command
    assert f"HC_AGENT_DIRECTORY={str(tmp_path.resolve())}" in command
    assert "HC_TMUX_SESSION=hc_1_dave" in command


def test_parse_harness_rejects_multiple() -> None:
    with pytest.raises(HarnessError):
        parse_harness(True, True, False)


def test_parse_harness_supports_shell() -> None:
    assert parse_harness(False, False, False, True) == "shell"
    with pytest.raises(HarnessError):
        parse_harness(True, False, False, True)
