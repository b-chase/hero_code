from pathlib import Path
import json
import re
import urllib.error
from dataclasses import replace

import pytest
import yaml

from hero_code import harness as harness_module
from hero_code.config import Config
from hero_code.harness import (
    HarnessError,
    _slug_path,
    agent_command,
    parse_harness,
    resolve_local_target,
    shell_command,
    shell_command_with_env,
)
from hero_code.state import StateStore


def make_session(tmp_path: Path, harness: str = "codex"):
    return StateStore(tmp_path / "state").create("dave", harness, tmp_path)


def test_codex_yolo_and_prompt(tmp_path: Path) -> None:
    session = make_session(tmp_path, "codex")

    cmd = agent_command(session, prompt="hello there", yolo=True)

    assert cmd[0] == "codex"
    assert "--cd" in cmd
    assert cmd[cmd.index("--cd") + 1] == str(tmp_path.resolve())
    assert "--dangerously-bypass-approvals-and-sandbox" in cmd
    assert cmd[-1] == "hello there"
    # HC_* env injection for codex's sanitized MCP launcher env
    assert "-c" in cmd
    assert any(
        arg.startswith("mcp_servers.hc.env.HC_AGENT_NAME=") for arg in cmd
    ), f"missing HC_AGENT_NAME override in {cmd}"


def test_codex_resume_uses_last_for_workspace(tmp_path: Path) -> None:
    session = make_session(tmp_path, "codex")

    cmd = agent_command(session, prompt="continue this", resume=True)

    assert cmd[:3] == ["codex", "resume", "--last"]
    assert "--cd" in cmd
    assert cmd[cmd.index("--cd") + 1] == str(tmp_path.resolve())
    assert cmd[-1] == "continue this"


def test_codex_resume_uses_bound_session_id(tmp_path: Path) -> None:
    session_id = "019f586d-3b5d-7c50-b969-a5fe768105dc"
    session = replace(make_session(tmp_path, "codex"), resume_id=session_id)

    cmd = agent_command(session, resume=True)

    assert cmd[:3] == ["codex", "resume", session_id]


def test_codex_injects_all_hc_env_vars(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Codex strips env before spawning MCP servers, so HC_* must be
    threaded through codex's -c mcp_servers.hc.env.<KEY>=<val> overrides.

    Values must be quoted as TOML strings — codex parses `-c` values as
    TOML, so unquoted `HC_AGENT_NUMBER=12` would parse as integer and
    codex rejects it ("expected a string").
    """
    monkeypatch.delenv("HC_AGENT_NAME", raising=False)
    session = make_session(tmp_path, "codex")

    cmd = agent_command(session)

    expected_keys = {
        "HC_AGENT_NAME",
        "HC_AGENT_NUMBER",
        "HC_AGENT_HARNESS",
        "HC_AGENT_DIRECTORY",
        "HC_TMUX_SESSION",
        "HC_AGENT_FAMILY_ID",
        "HC_AGENT_PARENT_SESSION",
        "HC_AGENT_EPHEMERAL",
        "HC_AGENT_RESUME_ID",
    }
    overrides = {
        arg.removeprefix("mcp_servers.hc.env.").split("=", 1)[0]: (
            arg.split("=", 1)[1]
        )
        for arg in cmd
        if arg.startswith("mcp_servers.hc.env.")
    }
    assert set(overrides) == expected_keys
    for key, value in overrides.items():
        assert value.startswith('"') and value.endswith('"'), (
            f"{key}={value!r} is not a TOML string — codex will reject it"
        )


def test_codex_injects_team_credentials_into_sanitized_mcp_env(tmp_path: Path) -> None:
    session = make_session(tmp_path, "codex")
    team_env = {
        "HC_TEAM_PROJECT_ID": "project-id",
        "HC_TEAM_CONTEXT_LINEAGE_ID": "lineage-id",
        "HC_AGENT_CONTEXT_LINEAGE_ID": "lineage-id",
        "HC_TEAM_CREDENTIAL_FILE": "/protected/credential.json",
    }

    cmd = agent_command(session, extra_env=team_env)

    for key, value in team_env.items():
        expected = f'mcp_servers.hc.env.{key}="{value}"'
        assert expected in cmd


def test_claude_yolo_and_prompt(tmp_path: Path) -> None:
    session = make_session(tmp_path, "claude")

    cmd = agent_command(session, prompt="hello", yolo=True)

    assert cmd[:3] == ["claude", "--name", "dave"]
    assert "--plugin-dir" in cmd
    plugin_dir = Path(cmd[cmd.index("--plugin-dir") + 1])
    assert (plugin_dir / ".claude-plugin" / "plugin.json").is_file()
    assert (plugin_dir / "hooks" / "hooks.json").is_file()
    assert "--dangerously-skip-permissions" in cmd
    assert cmd[-1] == "hello"
    # Allowlist for hc-mcp tools so async traffic doesn't stall on prompts
    assert "--allowed-tools" in cmd
    tools = cmd[cmd.index("--allowed-tools") + 1]
    assert "mcp__hc__convo_send" in tools
    assert "mcp__hc__convo_history" in tools
    assert "mcp__hc__identity_checkpoint" in tools
    assert "mcp__hc__peek_hc_agent" not in tools


def test_claude_brief_plugin_override_must_be_complete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_CLAUDE_BRIEF_PLUGIN_DIR", str(tmp_path / "missing"))
    session = make_session(tmp_path, "claude")

    with pytest.raises(HarnessError, match="brief plugin is incomplete"):
        agent_command(session)


def test_claude_resume_uses_bound_session_id(tmp_path: Path) -> None:
    session = make_session(tmp_path, "claude")

    cmd = agent_command(session, resume=True)

    assert cmd[:3] == ["claude", "--name", "dave"]
    assert cmd[cmd.index("--resume") + 1] == session.resume_id
    assert "--allowed-tools" in cmd


def test_antigravity_uses_exact_conversation_id_and_yolo(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("hero_code.harness._antigravity_executable", lambda: "agv")
    session = replace(make_session(tmp_path, "antigravity"), resume_id="e12b58cd-42c5-461f-98bf-657c498d7ac7")

    cmd = agent_command(session, prompt="continue", yolo=True, resume=True)

    assert cmd == [
        "agv",
        "--conversation",
        session.resume_id,
        "--dangerously-skip-permissions",
        "--prompt-interactive",
        "continue",
    ]
    assert "--model" not in cmd


def test_antigravity_refuses_unsafe_latest_resume(tmp_path: Path) -> None:
    session = replace(make_session(tmp_path, "antigravity"), resume_id="")

    with pytest.raises(HarnessError, match="exact conversation ID"):
        agent_command(session, resume=True)


def test_opencode_yolo_uses_native_permission_override(tmp_path: Path) -> None:
    session = make_session(tmp_path, "opencode")

    cmd = agent_command(session, yolo=True)

    assert cmd[0] == "env"
    assert 'OPENCODE_PERMISSION={"*":"allow"}' in cmd
    inline = next(item for item in cmd if item.startswith("OPENCODE_CONFIG_CONTENT="))
    assert json.loads(inline.split("=", 1)[1])["mcp"]["hc"]["command"] == ["hc-mcp"]
    assert "--dangerously-skip-permissions" not in cmd


def test_opencode_hosted_provider_model_is_exact(tmp_path: Path) -> None:
    session = StateStore(tmp_path / "state").create(
        "dave", "opencode", tmp_path,
        provider="openrouter", model="deepseek/deepseek-v4-pro",
    )

    cmd = agent_command(session)

    assert cmd[cmd.index("--model") + 1] == "openrouter/deepseek/deepseek-v4-pro"


def test_opencode_scoped_mcp_preserves_user_inline_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(
        "OPENCODE_CONFIG_CONTENT",
        json.dumps({"theme": "user", "mcp": {"other": {"type": "remote"}}}),
    )

    cmd = agent_command(make_session(tmp_path, "opencode"))

    inline = next(item for item in cmd if item.startswith("OPENCODE_CONFIG_CONTENT="))
    config = json.loads(inline.split("=", 1)[1])
    assert config["theme"] == "user"
    assert config["mcp"]["other"] == {"type": "remote"}
    assert config["mcp"]["hc"] == {
        "type": "local", "command": ["hc-mcp"], "enabled": True
    }


def test_opencode_resume_uses_exact_session(tmp_path: Path) -> None:
    session = replace(make_session(tmp_path, "opencode"), resume_id="ses_exact")

    cmd = agent_command(session, prompt="go", resume=True)

    assert cmd[cmd.index("opencode"):] == [
        "opencode", str(tmp_path.resolve()), "--session", "ses_exact", "--prompt", "go"
    ]


def test_opencode_local_model_uses_llamacpp_provider(tmp_path: Path) -> None:
    session = StateStore(tmp_path / "state").create(
        "dave",
        "opencode",
        tmp_path,
        local_model="llamacpp/gemma4:26b-mq3k",
        local_agent=None,
    )

    cmd = agent_command(session, prompt="go")

    assert cmd[cmd.index("opencode"):] == [
        "opencode",
        str(tmp_path.resolve()),
        "--model",
        "llamacpp/gemma4:26b-mq3k",
        "--prompt",
        "go",
    ]


def test_opencode_local_model_resume_uses_exact_session(tmp_path: Path) -> None:
    session = StateStore(tmp_path / "state").create(
        "dave",
        "opencode",
        tmp_path,
        local_model="llamacpp/gemma4:26b-mq3k",
        local_agent="local-build",
    )

    session = replace(session, resume_id="ses_local")
    cmd = agent_command(session, prompt="go", resume=True)

    assert cmd[cmd.index("opencode"):] == [
        "opencode",
        str(tmp_path.resolve()),
        "--session",
        "ses_local",
        "--model",
        "llamacpp/gemma4:26b-mq3k",
        "--agent",
        "local-build",
        "--prompt",
        "go",
    ]


def test_hermes_defaults_to_openrouter_without_local_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        harness_module,
        "_hermes_hc_mcp_path",
        lambda session, extra_env=None: "/hc/hermes/bin:/usr/bin",
    )
    session = StateStore(tmp_path / "state").create(
        "dave",
        "hermes",
        tmp_path,
    )

    cmd = agent_command(session, prompt="go")

    assert cmd == [
        "env",
        "PATH=/hc/hermes/bin:/usr/bin",
        "hermes",
        "chat",
        "--provider",
        "openrouter",
        "-q",
        "go",
    ]


def test_hermes_local_model_uses_isolated_profile_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        harness_module,
        "_hermes_hc_mcp_path",
        lambda session, extra_env=None: "/hc/hermes/bin:/usr/bin",
    )
    session = StateStore(tmp_path / "state").create(
        "dave",
        "hermes",
        tmp_path,
        local_model="llamacpp/qwen3.6:27b",
        local_agent=str(tmp_path / ".hermes-local"),
    )

    cmd = agent_command(session, prompt="go", yolo=True)

    assert cmd == [
        "env",
        "PATH=/hc/hermes/bin:/usr/bin",
        f"HERMES_HOME={tmp_path / '.hermes-local'}",
        "OPENAI_API_KEY=local",
        "hermes",
        "chat",
        "--provider",
        "custom",
        "--model",
        "qwen3.6:27b",
        "--yolo",
        "-q",
        "go",
    ]


def test_local_agent_uses_custom_local_brain_harness(tmp_path: Path) -> None:
    session = StateStore(tmp_path / "state").create(
        "dave",
        "local_agent",
        tmp_path,
        local_model="llamacpp/gemma4:26b-mq3k",
    )

    cmd = agent_command(session, prompt="go")

    assert cmd == [
        "oj_agent",
        "--workspace",
        str(tmp_path.resolve()),
        "--model",
        "llamacpp/gemma4:26b-mq3k",
        "--prompt",
        "go",
    ]


def test_local_agent_defaults_to_repl_without_prompt(tmp_path: Path) -> None:
    session = StateStore(tmp_path / "state").create(
        "dave",
        "local_agent",
        tmp_path,
        local_model="llamacpp/gemma4:26b-mq3k",
    )

    cmd = agent_command(session)

    assert cmd == [
        "oj_agent",
        "--workspace",
        str(tmp_path.resolve()),
        "--model",
        "llamacpp/gemma4:26b-mq3k",
        "--repl",
    ]


def test_pi_local_model_uses_llama_server_provider(tmp_path: Path) -> None:
    session = StateStore(tmp_path / "state").create(
        "dave",
        "pi",
        tmp_path,
        local_model="llama3-2-1b:pi-helper",
        local_agent="http://127.0.0.1:8012",
    )

    cmd = agent_command(session, prompt="stand by")

    session_id_index = cmd.index("--session-id")
    assert cmd[session_id_index + 1] == session.resume_id
    del cmd[session_id_index : session_id_index + 2]
    assert cmd == [
        "env",
        "LLAMA_SERVER_URL=http://127.0.0.1:8012",
        "pi",
        "--approve",
        "--provider",
        "llama-server=http://127.0.0.1:8012",
        "--model",
        "llama3-2-1b:pi-helper",
        "stand by",
    ]


def test_pi_default_url_keeps_bare_llama_server_and_matches_config(tmp_path: Path) -> None:
    """Dedup hazard (helga #10): `config.DEFAULT_LOCAL_BASE_URL` (OpenAI client, /v1) and the
    pi llama-server URL must share one port and differ only by the /v1 suffix. The two constants
    agree, and a *default* pi command builds `llama-server=<bare>` — a /v1 leak here would break
    pi launches."""
    from hero_code.config import DEFAULT_LOCAL_BASE_URL, DEFAULT_LOCAL_LLAMA_SERVER

    bare = DEFAULT_LOCAL_LLAMA_SERVER.rstrip("/")
    assert DEFAULT_LOCAL_BASE_URL == bare + "/v1"
    assert DEFAULT_LOCAL_BASE_URL.removesuffix("/v1").rstrip("/") == bare
    assert not DEFAULT_LOCAL_LLAMA_SERVER.endswith("/v1")

    session = StateStore(tmp_path / "state").create(
        "dave", "pi", tmp_path, local_model="llama3-2-1b:pi-helper"
    )
    cmd = agent_command(session, prompt="stand by")
    joined = " ".join(cmd)
    assert f"llama-server={DEFAULT_LOCAL_LLAMA_SERVER}" in joined
    assert f"LLAMA_SERVER_URL={DEFAULT_LOCAL_LLAMA_SERVER}" in joined
    assert DEFAULT_LOCAL_BASE_URL not in joined  # /v1 must not leak into pi launches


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
    assert "HC_AGENT_NUMBER=2" in command
    assert "HC_AGENT_HARNESS=codex" in command
    assert f"HC_AGENT_DIRECTORY={str(tmp_path.resolve())}" in command
    assert "HC_TMUX_SESSION=hc_2_dave" in command
    assert "HC_AGENT_FAMILY_ID=" in command
    assert "HC_AGENT_EPHEMERAL=0" in command


def test_home_shell_is_not_exported_as_agent_spawner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_AGENT_NAME", "home")
    monkeypatch.setenv("HC_AGENT_HARNESS", "shell")

    env = harness_module.hc_agent_env(make_session(tmp_path, "codex"))

    assert "HC_SPAWNER_NAME" not in env


def test_real_agent_is_still_exported_as_spawner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_AGENT_NAME", "planner")
    monkeypatch.setenv("HC_AGENT_HARNESS", "claude")

    env = harness_module.hc_agent_env(make_session(tmp_path, "codex"))

    assert env["HC_SPAWNER_NAME"] == "planner"


def test_parse_harness_rejects_multiple() -> None:
    with pytest.raises(HarnessError):
        parse_harness(True, True, False)


def test_parse_harness_supports_shell() -> None:
    assert parse_harness(False, False, False, True) == "shell"
    with pytest.raises(HarnessError):
        parse_harness(True, False, False, True)


def test_parse_harness_supports_gemini_alias() -> None:
    assert parse_harness(False, False, False, gemini=True) == "antigravity"


def test_parse_harness_local_defers_to_registry_unless_opencode_forced() -> None:
    assert parse_harness(False, False, False, False) is None
    assert parse_harness(False, False, True, False, "opencode") == "opencode"


def test_parse_harness_harness_flag_wins_over_aliases() -> None:
    assert parse_harness(True, False, False, False, "codex") == "codex"
    with pytest.raises(HarnessError):
        parse_harness(False, False, True, False, "codex")


def test_parse_harness_supports_prime_agent() -> None:
    assert parse_harness(False, False, False, prime_agent=True) == "prime_agent"
    assert parse_harness(False, False, False, False, "prime_agent") == "prime_agent"


def test_parse_harness_supports_crush() -> None:
    assert parse_harness(False, False, False, crush=True) == "crush"
    assert parse_harness(False, False, False, False, "crush") == "crush"


def test_crush_command_uses_cwd_yolo_and_exact_resume(tmp_path: Path) -> None:
    session = replace(
        make_session(tmp_path, "crush"),
        resume_id="019f586d-3b5d-7c50-b969-a5fe768105dc",
    )

    assert agent_command(session, yolo=True, resume=True) == [
        "crush",
        "--cwd",
        str(tmp_path.resolve()),
        "--session",
        session.resume_id,
        "--yolo",
    ]


def test_crush_rejects_initial_prompt(tmp_path: Path) -> None:
    with pytest.raises(HarnessError, match="--prompt is not supported for Crush"):
        agent_command(make_session(tmp_path, "crush"), prompt="inspect this repo")


def test_crush_local_profile_is_launch_scoped(tmp_path: Path) -> None:
    profile_dir = tmp_path / "crush-profile"
    session = replace(
        make_session(tmp_path, "crush"),
        local_model="llamacpp/gemma4:12b-qat",
        local_agent=str(profile_dir),
    )

    assert agent_command(session) == [
        "env",
        f"CRUSH_GLOBAL_CONFIG={profile_dir}",
        f"CRUSH_GLOBAL_DATA={profile_dir / 'global-data'}",
        "crush",
        "--cwd",
        str(tmp_path.resolve()),
    ]


def test_prepare_local_crush_config_selects_model_and_hc_mcp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(harness_module.shutil, "which", lambda command: "/bin/crush")
    monkeypatch.setenv("CRUSH_GLOBAL_CONFIG", str(tmp_path / "missing-global"))
    config = Config(local_base_url="http://127.0.0.1:8012/v1")

    path = harness_module._prepare_local_crush_config(
        config, "llamacpp/gemma4:12b-qat", workspace=tmp_path
    )

    content = (Path(path) / "crushrc").read_text()
    assert "provider add local_brain" in content
    assert "--type llamacpp --base-url http://127.0.0.1:8012" in content
    assert "model large local_brain/gemma4:12b-qat --think" in content
    assert "model small local_brain/gemma4:12b-qat --think" in content
    assert "mcp add hc --command hc-mcp" in content


def test_prepare_local_crush_config_supports_openai_compat_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(harness_module.shutil, "which", lambda command: "/bin/crush")
    config = Config(local_base_url="http://127.0.0.1:8012/v1")

    path = harness_module._prepare_local_crush_config(
        config,
        "llamacpp/escha-qwen36-35b-a3b-w2-131k",
        workspace=tmp_path,
        runtime_backend="escha_sglang",
        context_window=131_072,
    )

    content = (Path(path) / "crushrc").read_text()
    assert "--type openai-compat" in content
    assert "--base-url http://127.0.0.1:8012/v1 --api-key local" in content
    assert "--context-window 131072" in content


def test_parse_harness_prime_agent_conflicts_with_other_flags() -> None:
    with pytest.raises(HarnessError):
        parse_harness(True, False, False, prime_agent=True)
    with pytest.raises(HarnessError):
        parse_harness(False, False, False, True, prime_agent=True)
    with pytest.raises(HarnessError):
        parse_harness(False, False, False, False, "codex", prime_agent=True)


def test_parse_harness_prime_agent_is_keyword_tail() -> None:
    """Positional callers predating --prime must keep working unchanged."""
    assert parse_harness(False, False, False, True) == "shell"
    assert parse_harness(False, False, False, False) is None


def test_prime_agent_version_is_pinned() -> None:
    """D8: HC depends on four internal prime-agent behaviors, so the version is pinned."""
    assert harness_module.PRIME_AGENT_COMMAND == "prime-agent"
    assert re.fullmatch(r"\d+\.\d+\.\d+", harness_module.PRIME_AGENT_PINNED_VERSION)


def test_resolve_local_target_starts_brain_and_validates_opencode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "local_brain"
    (repo / "bin").mkdir(parents=True)
    start_brain = repo / "bin" / "start_brain"
    start_brain.write_text("#!/bin/sh\n")
    start_brain.chmod(0o755)
    (repo / "models.yaml").write_text(
        "\n".join(
            [
                "schema_version: 2",
                "models:",
                "- server_alias: gemma4:26b-mq3k",
                "  opencode_model: llamacpp/gemma4:26b-mq3k",
                "  harness_agent: null",
            ]
        )
    )
    opencode_config = tmp_path / "opencode.json"
    opencode_config.write_text(
        json.dumps(
            {
                "provider": {
                    "llamacpp": {
                        "models": {
                            "gemma4:26b-mq3k": {
                                "name": "Gemma 4 26B mixed-Q3K via llama.cpp"
                            }
                        }
                    }
                },
                "agent": {},
            }
        )
    )
    config = Config(
        local_base_url="http://127.0.0.1:8012/v1",
        local_brain_repo=str(tmp_path / "missing"),
        local_start_brain=str(start_brain),
        local_opencode_config=str(opencode_config),
    )

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return json.dumps(
                {"data": [{"id": "gemma4:26b-mq3k"}]}
            ).encode()

    urlopen_calls = 0

    def fake_urlopen(url, timeout):
        nonlocal urlopen_calls
        urlopen_calls += 1
        if urlopen_calls == 1:
            raise urllib.error.URLError("connection refused")
        return Resp()

    popen_calls = []

    class Proc:
        returncode = None

        def __init__(self, argv, **kwargs):
            popen_calls.append((argv, kwargs))

        def poll(self):
            return None

    monkeypatch.setattr("hero_code.harness.urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr("hero_code.harness.subprocess.Popen", Proc)
    monkeypatch.setattr("hero_code.harness.time.sleep", lambda seconds: None)
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))

    assert resolve_local_target(config) == ("opencode", "llamacpp/gemma4:26b-mq3k", None)
    assert popen_calls[0][0] == [str(start_brain.resolve())]


def test_resolve_local_target_can_override_to_prime_agent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "local_brain"
    (repo / "bin").mkdir(parents=True)
    start_brain = repo / "bin" / "start_brain"
    start_brain.write_text("#!/bin/sh\n")
    start_brain.chmod(0o755)
    (repo / "models.yaml").write_text(
        "\n".join(
            [
                "schema_version: 2",
                "models:",
                "- server_alias: muse-glimmer-30b",
                "  opencode_model: llamacpp/muse-glimmer-30b",
                "  pi_model: muse-glimmer-30b",
                "  harness_runner: hermes",
            ]
        )
    )
    config = Config(local_brain_repo=str(repo), local_start_brain=str(start_brain))

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return json.dumps({"data": [{"id": "muse-glimmer-30b"}]}).encode()

    monkeypatch.setattr(
        "hero_code.harness.urllib.request.urlopen", lambda url, timeout: Resp()
    )
    monkeypatch.setattr(
        "hero_code.harness.shutil.which", lambda command: "/usr/bin/prime-agent"
    )

    assert resolve_local_target(config, harness_override="prime_agent") == (
        "prime_agent",
        "muse-glimmer-30b",
        None,
    )


def test_resolve_local_target_can_select_local_agent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "local_brain"
    (repo / "bin").mkdir(parents=True)
    start_brain = repo / "bin" / "start_brain"
    start_brain.write_text("#!/bin/sh\n")
    start_brain.chmod(0o755)
    (repo / "models.yaml").write_text(
        "\n".join(
            [
                "schema_version: 2",
                "models:",
                "- server_alias: gemma4:26b-mq3k",
                "  opencode_model: llamacpp/gemma4:26b-mq3k",
                "  harness_runner: local_agent",
                "  harness_agent: local-build",
            ]
        )
    )
    config = Config(
        local_brain_repo=str(repo),
        local_start_brain=str(start_brain),
    )

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return json.dumps(
                {"data": [{"id": "gemma4:26b-mq3k"}]}
            ).encode()

    monkeypatch.setattr(
        "hero_code.harness.urllib.request.urlopen",
        lambda url, timeout: Resp(),
    )
    monkeypatch.setattr("hero_code.harness.shutil.which", lambda name: "/usr/bin/oj_agent" if name == "oj_agent" else None)

    assert resolve_local_target(config) == (
        "local_agent",
        "llamacpp/gemma4:26b-mq3k",
        "local-build",
    )


def test_resolve_local_target_can_select_hermes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "agent_work" / "local_brain"
    (repo / "bin").mkdir(parents=True)
    start_brain = repo / "bin" / "start_brain"
    start_brain.write_text("#!/bin/sh\n")
    start_brain.chmod(0o755)
    (repo / "models.yaml").write_text(
        "\n".join(
            [
                "schema_version: 2",
                "models:",
                "- server_alias: qwen3.6:27b",
                "  opencode_model: llamacpp/qwen3.6:27b",
                "  harness_runner: hermes",
                "  harness_agent: local-default",
            ]
        )
    )
    profile = tmp_path / "agent_work" / "profiles" / "hermes" / "local-default"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text(
        "model:\n  provider: custom\nterminal:\n  cwd: /wrong/project\n"
    )
    (profile / "SOUL.md").write_text("# Local\n")
    overlay = tmp_path / "agent_work" / ".hermes"
    overlay.mkdir(parents=True)
    (overlay / "config.yaml").write_text(
        "mcp_servers:\n  agent_work:\n    command: project-mcp\n"
    )
    config = Config(
        local_brain_repo=str(repo),
        local_start_brain=str(start_brain),
    )

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return json.dumps({"data": [{"id": "qwen3.6:27b"}]}).encode()

    monkeypatch.setattr(
        "hero_code.harness.urllib.request.urlopen",
        lambda url, timeout: Resp(),
    )
    monkeypatch.setattr(
        "hero_code.harness.shutil.which",
        lambda name: "/usr/bin/hermes" if name == "hermes" else None,
    )
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state-home"))

    assert resolve_local_target(config, workspace=tmp_path / "agent_work") == (
        "hermes",
        "llamacpp/qwen3.6:27b",
        str(
            tmp_path
            / "state-home"
            / "local_brain"
            / "hermes"
            / _slug_path(tmp_path / "agent_work")
            / "local-default"
        ),
    )
    assert (
        tmp_path
        / "state-home"
        / "local_brain"
        / "hermes"
        / _slug_path(tmp_path / "agent_work")
        / "local-default"
        / "config.yaml"
    ).exists()
    materialized = yaml.safe_load(
        (
            tmp_path
            / "state-home"
            / "local_brain"
            / "hermes"
            / _slug_path(tmp_path / "agent_work")
            / "local-default"
            / "config.yaml"
        ).read_text()
    )
    assert materialized["terminal"]["cwd"] == str(
        (tmp_path / "agent_work").resolve()
    )
    assert materialized["mcp_servers"]["agent_work"]["command"] == "project-mcp"


def test_resolve_local_target_can_select_hermes_alternate_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "agent_work" / "local_brain"
    (repo / "bin").mkdir(parents=True)
    start_brain = repo / "bin" / "start_brain"
    start_brain.write_text("#!/bin/sh\n")
    start_brain.chmod(0o755)
    (repo / "models.yaml").write_text(
        "\n".join(
            [
                "schema_version: 2",
                "models:",
                "- server_alias: gemma4:e4b",
                "  opencode_model: llamacpp/gemma4:e4b",
                "  harness_runner: hermes",
                "  harness_agent: local-default",
                "  alternates:",
                "  - alias: gemma4:e4b-helper",
                "    harness_runner: hermes",
                "    harness_agent: local-helper",
            ]
        )
    )
    profile = tmp_path / "agent_work" / "profiles" / "hermes" / "local-helper"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("model:\n  provider: custom\n")
    (profile / "SOUL.md").write_text("# Helper\n")
    config = Config(
        local_brain_repo=str(repo),
        local_start_brain=str(start_brain),
    )

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return json.dumps({"data": [{"id": "gemma4:e4b-helper"}]}).encode()

    monkeypatch.setattr(
        "hero_code.harness.urllib.request.urlopen",
        lambda url, timeout: Resp(),
    )
    monkeypatch.setattr(
        "hero_code.harness.shutil.which",
        lambda name: "/usr/bin/hermes" if name == "hermes" else None,
    )
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state-home"))

    assert resolve_local_target(
        config,
        requested_alias="gemma4:e4b-helper",
        workspace=tmp_path / "agent_work",
    ) == (
        "hermes",
        "llamacpp/gemma4:e4b",
        str(
            tmp_path
            / "state-home"
            / "local_brain"
            / "hermes"
            / _slug_path(tmp_path / "agent_work")
            / "local-helper"
        ),
    )


def test_resolve_local_target_can_select_pi(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "agent_work" / "local_brain"
    (repo / "bin").mkdir(parents=True)
    start_brain = repo / "bin" / "start_brain"
    start_brain.write_text("#!/bin/sh\n")
    start_brain.chmod(0o755)
    (repo / "models.yaml").write_text(
        "\n".join(
            [
                "schema_version: 2",
                "models:",
                "- server_alias: llama3-2-1b:pi-helper",
                "  opencode_model: llama3-2-1b:pi-helper",
                "  pi_model: llama3-2-1b:pi-helper",
                "  harness_runner: pi",
            ]
        )
    )
    config = Config(
        local_base_url="http://127.0.0.1:8012/v1",
        local_brain_repo=str(repo),
        local_start_brain=str(start_brain),
    )

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return json.dumps({"data": [{"id": "llama3-2-1b:pi-helper"}]}).encode()

    monkeypatch.setattr(
        "hero_code.harness.urllib.request.urlopen",
        lambda url, timeout: Resp(),
    )
    monkeypatch.setattr(
        "hero_code.harness.shutil.which",
        lambda name: "/usr/bin/pi" if name == "pi" else None,
    )

    assert resolve_local_target(config, requested_alias="llama3-2-1b:pi-helper") == (
        "pi",
        "llama3-2-1b:pi-helper",
        "http://127.0.0.1:8012",
    )


def test_resolve_local_target_rejects_wrong_running_alias(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "local_brain"
    (repo / "bin").mkdir(parents=True)
    start_brain = repo / "bin" / "start_brain"
    start_brain.write_text("#!/bin/sh\n")
    start_brain.chmod(0o755)
    (repo / "models.yaml").write_text("schema_version: 2\nmodels: []\n")
    config = Config(local_brain_repo=str(repo), local_start_brain=str(start_brain))

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return json.dumps({"data": [{"id": "qwen3.6:27b"}]}).encode()

    monkeypatch.setattr(
        "hero_code.harness.urllib.request.urlopen",
        lambda url, timeout: Resp(),
    )

    with pytest.raises(HarnessError, match="already serving"):
        resolve_local_target(config, requested_alias="gemma4:e4b-helper")


def test_resolve_local_target_rejects_missing_local_opencode_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "local_brain"
    (repo / "bin").mkdir(parents=True)
    start_brain = repo / "bin" / "start_brain"
    start_brain.write_text("#!/bin/sh\n")
    start_brain.chmod(0o755)
    (repo / "models.yaml").write_text(
        "\n".join(
            [
                "schema_version: 2",
                "models:",
                "- server_alias: gemma4:26b-mq3k",
                "  opencode_model: llamacpp/gemma4:26b-mq3k",
            ]
        )
    )
    opencode_config = tmp_path / "opencode.json"
    opencode_config.write_text(
        json.dumps({"provider": {"llamacpp": {"models": {}}}, "agent": {}})
    )
    config = Config(
        local_brain_repo=str(repo),
        local_start_brain=str(start_brain),
        local_opencode_config=str(opencode_config),
    )

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return json.dumps(
                {"data": [{"id": "gemma4:26b-mq3k"}]}
            ).encode()

    monkeypatch.setattr(
        "hero_code.harness.urllib.request.urlopen",
        lambda url, timeout: Resp(),
    )

    with pytest.raises(HarnessError, match="refusing to fall back"):
        resolve_local_target(config)


def _prime_agent_session(tmp_path: Path) -> "object":
    """Built through StateStore so the dictated resume_id path is exercised."""
    return make_session(tmp_path, "prime_agent")


def test_prime_agent_command_dictates_transcript_path_and_never_continues(tmp_path: Path) -> None:
    session = _prime_agent_session(tmp_path)
    cmd = agent_command(session, prompt="hello")
    assert "--resume" in cmd
    assert cmd[cmd.index("--resume") + 1] == session.resume_id
    # -c/--continue selects the newest session in the cwd, which is ambiguous
    # between sibling agents sharing a workspace.
    assert "-c" not in cmd and "--continue" not in cmd


def test_prime_agent_command_uses_hc_owned_daemon_socket(tmp_path: Path) -> None:
    cmd = agent_command(_prime_agent_session(tmp_path))
    assert "--daemon-socket" in cmd


def test_prime_agent_command_unsets_rlm_depth(tmp_path: Path) -> None:
    """Otherwise a pane launched from inside an RLM session is a 'sub-agent'."""
    cmd = agent_command(_prime_agent_session(tmp_path))
    assert cmd[:1] == ["env"]
    assert "-u" in cmd and "RLM_DEPTH" in cmd


def test_prime_agent_command_carries_identity_by_flag_not_env(tmp_path: Path) -> None:
    session = _prime_agent_session(tmp_path)
    cmd = agent_command(session)
    marker = cmd[cmd.index("--append-system-prompt") + 1]
    assert session.name in marker and str(session.number) in marker
    # Identity must not be smuggled through the environment: prime-agent's
    # daemon spawns workers with its own env.
    assert not any(part.startswith("HC_AGENT_") for part in cmd)


def test_prime_agent_command_propagates_extra_env_into_extension(tmp_path: Path) -> None:
    """The provisioned team credential + lineage must reach the worker's tools.

    prime-agent's daemon drops HC_* before spawning workers, so the prime
    branch of agent_command bakes extra_env into the generated extension
    (the bridge reads it on every hc-tool call), rather than on the command
    line.
    """
    session = _prime_agent_session(tmp_path)
    cred = tmp_path / "credential.json"
    cred.write_text("{}")
    team_env = {
        "HC_TEAM_PROJECT_ID": "project-123",
        "HC_TEAM_CONTEXT_LINEAGE_ID": "lineage-456",
        "HC_AGENT_CONTEXT_LINEAGE_ID": "lineage-456",
        "HC_TEAM_CREDENTIAL_FILE": str(cred),
    }
    cmd = agent_command(session, extra_env=team_env)
    ext_path = Path(cmd[cmd.index("-e") + 1])
    body = ext_path.read_text()
    assert str(cred) in body
    assert "lineage-456" in body
    assert "project-123" in body


def test_prime_agent_rejects_yolo(tmp_path: Path) -> None:
    with pytest.raises(HarnessError):
        agent_command(_prime_agent_session(tmp_path), yolo=True)


def test_prime_agent_requires_a_dictated_transcript_path(tmp_path: Path) -> None:
    session = replace(_prime_agent_session(tmp_path), resume_id="")
    with pytest.raises(HarnessError):
        agent_command(session)


def test_prime_agent_passes_provider_and_model_through(tmp_path: Path) -> None:
    session = replace(_prime_agent_session(tmp_path), provider="anthropic", model="claude-opus-5")
    cmd = agent_command(session)
    assert cmd[cmd.index("--provider") + 1] == "anthropic"
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5"


def test_prime_agent_local_model_selects_local_brain_provider(tmp_path: Path) -> None:
    session = replace(_prime_agent_session(tmp_path), local_model="gemma4:12b-qat")
    cmd = agent_command(session)
    assert cmd[cmd.index("--provider") + 1] == "local_brain"
    assert cmd[cmd.index("--model") + 1] == "gemma4:12b-qat"
