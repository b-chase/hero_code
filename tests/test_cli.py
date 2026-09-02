import json
from pathlib import Path
from dataclasses import replace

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
    assert sessions[0].family_id == ""
    assert sessions[0].parent_session == ""
    assert not sessions[0].ephemeral
    assert created[0][0] == "dave"
    assert "HC_AGENT_NAME=dave" in created[0][1]
    assert "HC_AGENT_NUMBER=2" in created[0][1]
    assert "HC_MCP_TOKEN" not in created[0][1]
    assert not cli.mcp_token.registry_path().exists()


def test_installed_launcher_uses_project_venv_without_uv_path_lookup(
    tmp_path: Path,
) -> None:
    entrypoint = tmp_path / "project with spaces" / ".venv" / "bin" / "hc"

    script = cli._installed_launcher_script(entrypoint)

    assert script == f'#!/bin/sh\nexec \'{entrypoint}\' "$@"\n'
    assert "uv run" not in script


def test_family_flag_records_lineage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "parent")

    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: None)

    assert cli.main(["child", "--family", "--ephemeral"]) == 0

    session = StateStore(tmp_path / "state").resolve("child")
    assert session.family_id
    assert session.parent_session == "parent"
    assert session.ephemeral


def test_home_shell_launches_family_root_without_shell_parent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "home")
    monkeypatch.setenv("HC_AGENT_HARNESS", "shell")
    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: None)

    assert cli.main(["root-agent", "--family"]) == 0

    session = StateStore(tmp_path / "state").resolve("root-agent")
    assert session.family_id
    assert session.parent_session == ""


def test_ephemeral_requires_family_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))

    assert cli.main(["child", "--ephemeral"]) == 1

    assert StateStore(tmp_path / "state").all() == []


def test_resume_flag_is_passed_to_new_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    commands = []

    def fake_create(session, command):
        commands.append(command)

    monkeypatch.setattr(cli.tmux, "create_session", fake_create)
    monkeypatch.setattr(
        cli.session_resume,
        "select_inactive_resume_id",
        lambda session, active: "019f586d-3b5d-7c50-b969-a5fe768105dc",
    )

    assert cli.main(["dave", "--codex", "--resume", "--prompt", "continue"]) == 0

    assert "resume 019f586d-3b5d-7c50-b969-a5fe768105dc" in commands[0]


def test_explicit_resume_id_moves_a_codex_session_to_the_current_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    commands = []
    session_id = "019f762a-b87d-7770-aea9-a02ec5be7764"

    monkeypatch.setattr(
        cli.tmux,
        "create_session",
        lambda session, command: commands.append((session, command)),
    )

    assert cli.main([
        "max", "--codex", "--resume", "--resume-id", session_id, "--yolo"
    ]) == 0

    session = StateStore(tmp_path / "state").resolve("max")
    assert session.directory == str(tmp_path)
    assert session.resume_id == session_id
    assert session.yolo
    assert f"resume {session_id}" in commands[0][1]


def test_explicit_resume_id_requires_resume_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))

    assert cli.main([
        "max", "--codex", "--resume-id", "019f762a-b87d-7770-aea9-a02ec5be7764"
    ]) == 1
    assert StateStore(tmp_path / "state").all() == []


def test_claude_resume_discovers_existing_conversation_before_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    commands = []
    session_id = "e12b58cd-42c5-461f-98bf-657c498d7ac7"

    monkeypatch.setattr(
        cli.session_resume,
        "exact_resume_id",
        lambda session: session_id,
    )
    monkeypatch.setattr(
        cli.tmux,
        "create_session",
        lambda session, command: commands.append((session, command)),
    )

    assert cli.main(["clive", "--claude", "--resume", "--yolo"]) == 0

    session = StateStore(tmp_path / "state").resolve("clive")
    assert session.resume_id == session_id
    assert session.yolo
    assert f"--resume {session_id}" in commands[0][1]
    assert "--dangerously-skip-permissions" in commands[0][1]


def test_claude_resume_without_a_matching_history_does_not_create_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(cli.session_resume, "exact_resume_id", lambda session: "")
    monkeypatch.setattr(
        cli.tmux,
        "create_session",
        lambda session, command: pytest.fail("must not create a blank Claude session"),
    )

    assert cli.main(["clive", "--claude", "--resume"]) == 1
    assert StateStore(tmp_path / "state").all() == []


def test_gemini_alias_resumes_antigravity_by_exact_conversation_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    session_id = "e12b58cd-42c5-461f-98bf-657c498d7ac7"
    commands = []
    monkeypatch.setattr(
        cli.session_resume, "select_inactive_resume_id", lambda session, active: session_id
    )
    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: commands.append(command))

    assert cli.main(["dave", "--gemini", "--resume", "--yolo"]) == 0
    assert f"--conversation {session_id}" in commands[0]
    assert "--dangerously-skip-permissions" in commands[0]


def test_antigravity_launch_auto_provisions_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: None)

    assert cli.main(["sara", "--antigravity", "--yolo"]) == 0

    mcp = json.loads((tmp_path / ".agents" / "mcp_config.json").read_text())
    hooks = json.loads((tmp_path / ".agents" / "hooks.json").read_text())
    assert mcp["mcpServers"]["hc"]["command"] == "hc-mcp"
    assert (
        hooks["hero-code"]["PreInvocation"][0]["command"]
        == "hc-hook-antigravity-pre-invocation"
    )


def test_harness_flag_selects_session_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    created = []

    monkeypatch.setattr(
        cli,
        "resolve_local_target",
        lambda config, requested_alias=None, **kwargs: ("opencode", "llamacpp/test", None),
    )
    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: created.append((session, command)))

    assert cli.main(["dave", "--harness", "opencode", "--prompt", "hello"]) == 0

    session = StateStore(tmp_path / "state").resolve("dave")
    assert session.harness == "opencode"
    assert created[0][0].harness == "opencode"


def test_prime_flag_selects_prime_agent_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    created: list = []
    monkeypatch.setattr(
        cli.tmux, "create_session", lambda session, command: created.append((session, command))
    )

    assert cli.main(["dave", "--prime", "--prompt", "hello"]) == 0

    session = StateStore(tmp_path / "state").resolve("dave")
    assert session.harness == "prime_agent"
    assert created[0][0].harness == "prime_agent"


def test_prime_agent_harness_flag_matches_prime_alias(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: None)

    assert cli.main(["dave", "--harness", "prime_agent", "--prompt", "hello"]) == 0
    assert StateStore(tmp_path / "state").resolve("dave").harness == "prime_agent"


def test_prime_flag_conflicts_with_other_harness_flags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: None)

    assert cli.main(["dave", "--prime", "--codex"]) == 1
    assert cli.main(["dave", "--harness", "codex", "--prime"]) == 1


def test_crush_flag_selects_crush_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    crush_config = tmp_path / "config" / "crush" / "crush.json"
    crush_config.parent.mkdir(parents=True)
    crush_config.write_text(json.dumps({"options": {"debug": True}}))
    created: list = []
    monkeypatch.setattr(
        cli.tmux, "create_session", lambda session, command: created.append((session, command))
    )

    assert cli.main(["dave", "--crush"]) == 0
    assert StateStore(tmp_path / "state").resolve("dave").harness == "crush"
    assert created[0][1].endswith(f"crush --cwd {tmp_path.resolve()}")
    configured = json.loads(crush_config.read_text())
    assert configured["options"] == {"debug": True}
    assert configured["providers"]["local_brain"] == {
        "name": "local_brain",
        "base_url": "http://127.0.0.1:8012",
        "type": "llamacpp",
        "discover_models": True,
    }


def test_history_lists_past_and_current_agents_for_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    project = tmp_path / "project"
    project.mkdir()
    store = StateStore(tmp_path / "state")
    past = store.create("past", "claude", project)
    store.record_history(past, "started")
    store.delete("past")
    store.record_history(past, "stopped")
    current = store.create("current", "gemini", project)
    store.record_history(current, "started")

    assert cli.main(["history", str(project)]) == 0

    output = capsys.readouterr().out
    assert "past" in output
    assert "current" in output
    assert "active" in output
    assert "past" in output


def test_hermes_harness_does_not_resolve_local_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    created = []

    def fail_resolve_local_target(config, requested_alias=None):
        raise AssertionError("Hermes should only resolve local when --local is specified")

    monkeypatch.setattr(cli, "resolve_local_target", fail_resolve_local_target)
    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: created.append((session, command)))

    assert cli.main(["dave", "--hermes", "--prompt", "hello"]) == 0

    session = StateStore(tmp_path / "state").resolve("dave")
    assert session.harness == "hermes"
    assert session.local_model is None
    assert session.local_agent is None
    assert "--provider openrouter" in created[0][1]
    wrapper = (
        tmp_path / "state" / "hermes-mcp" / str(session.number) / "bin" / "hc-mcp"
    )
    assert wrapper.exists()
    assert "export HC_AGENT_NAME=dave" in wrapper.read_text()


def test_opencode_harness_is_hosted_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))

    def fail_resolve_local_target(*args, **kwargs):
        raise AssertionError("bare --opencode must not select local_brain")

    monkeypatch.setattr(cli, "resolve_local_target", fail_resolve_local_target)
    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: None)

    assert cli.main([
        "dave", "--opencode", "--model", "moonshotai/kimi-k2.5"
    ]) == 0
    session = StateStore(tmp_path / "state").resolve("dave")
    assert (session.provider, session.model) == ("moonshotai", "kimi-k2.5")
    assert session.local_model is None


def test_harness_flag_conflicts_with_compatibility_alias(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))

    assert cli.main(["dave", "--harness", "opencode", "--codex"]) == 1
    assert StateStore(tmp_path / "state").all() == []


def test_local_harness_override_is_allowed_for_local_modifier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    created = []

    def fake_resolve_local_target(
        config, requested_alias=None, workspace=None, harness_override=None
    ):
        assert requested_alias is None
        assert harness_override == "opencode"
        return ("hermes", "llamacpp/qwen3.6:27b", str(tmp_path / ".hermes-local"))

    monkeypatch.setattr(cli, "resolve_local_target", fake_resolve_local_target)
    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: created.append((session, command)))

    assert cli.main(["dave", "--local", "--harness", "opencode"]) == 0

    session = StateStore(tmp_path / "state").resolve("dave")
    assert session.harness == "opencode"
    assert session.local_model == "llamacpp/qwen3.6:27b"
    assert created[0][0].harness == "opencode"


def test_local_harness_override_rejects_non_local_harnesses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))

    def fake_resolve_local_target(
        config, requested_alias=None, workspace=None, harness_override=None
    ):
        return ("hermes", "llamacpp/qwen3.6:27b", str(tmp_path / ".hermes-local"))

    monkeypatch.setattr(cli, "resolve_local_target", fake_resolve_local_target)

    assert cli.main(["dave", "--local", "--harness", "codex"]) == 1
    assert StateStore(tmp_path / "state").all() == []


def test_helper_local_uses_configured_helper_alias(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    created = []
    requested_aliases = []

    def fake_resolve_local_target(
        config, requested_alias=None, workspace=None, harness_override=None
    ):
        requested_aliases.append(requested_alias)
        assert harness_override == "pi"
        return ("pi", "llama3-2-1b:pi-helper", "http://127.0.0.1:8012")

    monkeypatch.setattr(cli, "resolve_local_target", fake_resolve_local_target)
    monkeypatch.setattr(cli.tmux, "create_session", lambda session, command: created.append((session, command)))

    assert cli.main(["dave", "--helper-local", "--harness", "pi"]) == 0

    session = StateStore(tmp_path / "state").resolve("dave")
    assert requested_aliases == ["gemma4:e4b-pi-helper"]
    assert session.harness == "pi"
    assert session.local_model == "llama3-2-1b:pi-helper"
    assert created[0][0].harness == "pi"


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

    live_sessions = set()

    def fake_create(session, command):
        created.append((session, command))
        live_sessions.add(session.tmux_session)

    monkeypatch.setattr(cli.tmux, "has_session", lambda name: name in live_sessions)
    monkeypatch.setattr(cli.tmux, "create_session", fake_create)

    store = StateStore(tmp_path / "state")
    session = store.create("dave", "codex", tmp_path, yolo=True)
    store.update_status("dave", "Working: verify snapshot restore → relaunch dave")
    live_sessions.add(session.tmux_session)

    assert cli.main(["save"]) == 0
    store.clear()
    live_sessions.remove(session.tmux_session)
    assert cli.main(["restore"]) == 0

    restored = StateStore(tmp_path / "state").resolve("dave")
    assert restored.number == session.number
    assert restored.status == "Working: verify snapshot restore → relaunch dave"
    dave_creations = [item for item in created if item[0].name == "dave"]
    assert dave_creations[0][0].name == "dave"
    assert "--dangerously-bypass-approvals-and-sandbox" in dave_creations[0][1]
    assert not StateStore(tmp_path / "state").has_snapshot()


def test_restore_adopts_an_orphaned_tmux_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_PROJECTS_ROOT", str(tmp_path))
    store = StateStore(tmp_path / "state")
    dave = store.create("dave", "codex", tmp_path)
    store.save_snapshot()
    store.clear()

    live_sessions = {dave.tmux_session}
    created = []

    def fake_create(session, command):
        created.append(session)
        live_sessions.add(session.tmux_session)

    monkeypatch.setattr(cli.tmux, "has_session", lambda name: name in live_sessions)
    monkeypatch.setattr(cli.tmux, "create_session", fake_create)
    monkeypatch.setattr(cli.tmux, "configure_session", lambda session: None)

    assert cli.main(["restore"]) == 0

    restored = StateStore(tmp_path / "state").resolve("dave")
    assert restored.number == dave.number
    assert [session.name for session in created] == ["home"]
    assert not StateStore(tmp_path / "state").has_snapshot()


def test_restore_keeps_snapshot_when_a_session_fails_to_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_PROJECTS_ROOT", str(tmp_path))
    store = StateStore(tmp_path / "state")
    store.create("dave", "shell", tmp_path)
    store.save_snapshot()
    store.clear()

    live_sessions = set()

    def fake_create(session, command):
        if session.name == "dave":
            raise cli.tmux.TmuxError("simulated launch failure")
        live_sessions.add(session.tmux_session)

    monkeypatch.setattr(cli.tmux, "has_session", lambda name: name in live_sessions)
    monkeypatch.setattr(cli.tmux, "create_session", fake_create)

    assert cli.main(["restore"]) == 1

    assert StateStore(tmp_path / "state").has_snapshot()
    assert StateStore(tmp_path / "state").get_optional("dave") is None
    assert "Snapshot 'last' was retained" in capsys.readouterr().err


def test_ls_rebuilds_missing_home_as_a_login_shell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_PROJECTS_ROOT", str(tmp_path))
    store = StateStore(tmp_path / "state")
    home = store.create("home", "shell", tmp_path)

    live_sessions = set()
    commands = []

    def fake_create(session, command):
        commands.append((session, command))
        live_sessions.add(session.tmux_session)

    monkeypatch.setattr(cli.tmux, "has_session", lambda name: name in live_sessions)
    monkeypatch.setattr(cli.tmux, "create_session", fake_create)
    monkeypatch.setattr(cli.tmux, "status", lambda session: type("S", (), {"label": "running"})())
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)

    assert cli.main(["ls"]) == 0

    rebuilt = StateStore(tmp_path / "state").resolve("home")
    assert rebuilt.number == home.number == 1
    assert rebuilt.tmux_session in live_sessions
    assert "/bin/bash -l" in commands[0][1]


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

    live_sessions = set()

    def fake_create(session, command):
        created.append((session, command))
        live_sessions.add(session.tmux_session)

    monkeypatch.setattr(cli.tmux, "has_session", lambda name: name in live_sessions)
    monkeypatch.setattr(cli.tmux, "create_session", fake_create)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(cli.tmux, "status", lambda session: type("S", (), {"label": "running"})())

    assert cli.main(["ls"]) == 0

    assert StateStore(tmp_path / "state").resolve("dave").harness == "shell"
    assert any(item[0].name == "dave" for item in created)
    assert not StateStore(tmp_path / "state").has_snapshot()


def test_ls_does_not_prompt_non_interactively(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "shell", tmp_path)
    store.save_snapshot()
    store.clear()

    live_sessions = set()

    def fake_create(session, command):
        live_sessions.add(session.tmux_session)

    monkeypatch.setattr(cli.tmux, "has_session", lambda name: name in live_sessions)
    monkeypatch.setattr(cli.tmux, "create_session", fake_create)
    monkeypatch.setattr(cli.tmux, "status", lambda session: type("S", (), {"label": "running"})())
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)

    assert cli.main(["ls"]) == 0
    sessions = StateStore(tmp_path / "state").all()
    assert [session.name for session in sessions] == ["home"]
    assert StateStore(tmp_path / "state").has_snapshot()


def test_existing_identifier_joins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    session = store.create("dave", "codex", tmp_path)
    joined = []

    live_sessions = {session.tmux_session}

    def fake_create(home, command):
        live_sessions.add(home.tmux_session)

    monkeypatch.setattr(cli.tmux, "has_session", lambda name: name in live_sessions)
    monkeypatch.setattr(cli.tmux, "create_session", fake_create)
    monkeypatch.setattr(cli.tmux, "attach", lambda session: joined.append(session.name))

    assert cli.main(["dave"]) == 0
    assert joined == [session.name]


def test_home_adopts_mobile_bridge_shell_as_reserved_number_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_PROJECTS_ROOT", str(tmp_path))
    adopted = []

    monkeypatch.setattr(cli.tmux, "has_session", lambda name: name == "home")
    monkeypatch.setattr(
        cli.tmux,
        "rename_untracked",
        lambda old_name, session: adopted.append((old_name, session.tmux_session)),
    )

    assert cli.main(["home"]) == 0

    home = StateStore(tmp_path / "state").resolve("home")
    assert home.number == 1
    assert home.harness == "shell"
    assert adopted == [("home", "hc_1_home")]


def test_home_reassigns_a_stale_number_one_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_PROJECTS_ROOT", str(tmp_path))
    store = StateStore(tmp_path / "state")
    stale = store.create("clive", "claude", tmp_path)
    # Legacy state may still contain a non-home #1 from before the reservation.
    store.delete(stale.number)
    store.upsert(replace(stale, number=1, tmux_session="hc_1_clive"))

    live_sessions = set()
    monkeypatch.setattr(cli.tmux, "has_session", lambda name: name in live_sessions)
    monkeypatch.setattr(
        cli.tmux,
        "create_session",
        lambda session, command: live_sessions.add(session.tmux_session),
    )

    assert cli.main(["home"]) == 0

    assert StateStore(tmp_path / "state").resolve("home").number == 1
    assert StateStore(tmp_path / "state").resolve("clive").number == 2


def test_restore_remaps_legacy_number_one_agent_behind_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_PROJECTS_ROOT", str(tmp_path))
    store = StateStore(tmp_path / "state")
    dave = store.create("dave", "shell", tmp_path)
    store.delete(dave.number)
    store.upsert(replace(dave, number=1, tmux_session="hc_1_dave"))
    store.save_snapshot()
    store.clear()

    live_sessions = set()
    monkeypatch.setattr(cli.tmux, "has_session", lambda name: name in live_sessions)
    monkeypatch.setattr(
        cli.tmux,
        "create_session",
        lambda session, command: live_sessions.add(session.tmux_session),
    )

    assert cli.main(["restore"]) == 0

    restored = StateStore(tmp_path / "state").resolve("dave")
    assert StateStore(tmp_path / "state").resolve("home").number == 1
    assert restored.number == 2
    assert restored.tmux_session == "hc_2_dave"


def test_status_command_updates_blurb(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)

    assert cli.main([
        "status", "dave", "Working:", "fix", "tests", "→", "run", "the", "suite"
    ]) == 0

    assert StateStore(tmp_path / "state").resolve("dave").status == (
        "Working: fix tests → run the suite"
    )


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

    assert cli.main(["rename", "2", "chelsea"]) == 0

    session = StateStore(tmp_path / "state").resolve("chelsea")
    assert session.number == 2
    assert renamed == [("hc_2_dave", "hc_2_chelsea")]


def test_rename_moves_durable_identity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    cli.identity.remember("dave", "role", "Owns continuity")
    monkeypatch.setattr(cli.tmux, "rename", lambda old, new: None)

    assert cli.main(["rename", "dave", "chelsea"]) == 0

    assert cli.identity.load_profile("dave") == {}
    assert cli.identity.load_profile("chelsea") == {"role": "Owns continuity"}


def test_cleanup_preserves_durable_identity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    cli.identity.remember("dave", "role", "Survives session cleanup")
    monkeypatch.setattr(cli.tmux, "kill", lambda session: None)

    assert cli.main(["cleanup", "dave"]) == 0

    assert cli.identity.load_profile("dave") == {
        "role": "Survives session cleanup"
    }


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

    live_sessions = set()

    def fake_create(session, command):
        created.append(session)
        live_sessions.add(session.tmux_session)

    monkeypatch.setattr(cli.tmux, "has_session", lambda name: name in live_sessions)
    monkeypatch.setattr(cli.tmux, "create_session", fake_create)

    assert cli.main(["fresh"]) == 0

    assert next(session for session in created if session.name == "fresh").number == 2
    assert StateStore(tmp_path / "state").resolve("fresh").number == 2


def test_peek_command_prints_pane_tail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    peeked = []

    def fake_capture(session, lines=30):
        peeked.append((session.name, lines))
        return "compiling..."

    monkeypatch.setattr(cli.tmux, "capture_pane", fake_capture)

    assert cli.main(["peek", "dave", "-n", "12"]) == 0

    assert peeked == [("dave", 12)]
    assert "compiling..." in capsys.readouterr().out


def test_normalize_opencode_provider_model() -> None:
    assert cli._normalize_opencode_model(
        "openrouter", "deepseek/deepseek-v4-pro"
    ) == ("openrouter", "deepseek/deepseek-v4-pro")
    assert cli._normalize_opencode_model(
        None, "moonshotai/kimi-k2.5"
    ) == ("moonshotai", "kimi-k2.5")
    with pytest.raises(cli.HarnessError, match="conflicting"):
        cli._normalize_opencode_model("openrouter", "moonshotai/kimi-k2.5")
