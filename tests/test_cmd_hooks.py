import json
import pytest

from hero_code import cmd_hooks


@pytest.fixture(autouse=True)
def isolate_opencode_home(monkeypatch, tmp_path) -> None:
    root = tmp_path / "opencode-global"
    monkeypatch.setattr(
        cmd_hooks,
        "_opencode_paths",
        lambda: (root / "opencode.json", root / "plugins" / "hero-code.js"),
    )


def test_install_writes_matching_lifecycle_hooks_and_preserves_existing(
    monkeypatch, tmp_path
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    claude_path = project / ".claude" / "settings.local.json"
    claude_path.parent.mkdir()
    claude_path.write_text(json.dumps({"permissions": {"allow": ["Read"]}}))
    codex_path = tmp_path / "codex" / "hooks.json"
    monkeypatch.setattr(cmd_hooks, "_codex_hooks_path", lambda: codex_path)

    assert cmd_hooks._hooks_install(project) == 0

    claude = json.loads(claude_path.read_text())
    codex = json.loads(codex_path.read_text())
    assert claude["permissions"] == {"allow": ["Read"]}
    for settings in (claude, codex):
        assert any(
            entry["matcher"] == "startup|resume|clear|compact"
            for entry in settings["hooks"]["SessionStart"]
        )
        assert any(
            entry["matcher"] == "manual|auto"
            for entry in settings["hooks"]["PostCompact"]
        )


def test_codex_install_migrates_legacy_matcherless_entry(monkeypatch, tmp_path) -> None:
    path = tmp_path / "hooks.json"
    path.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {
                            "hooks": [
                                {"type": "command", "command": "hc-hook-session-start"},
                                {"type": "command", "command": "keep-me"},
                            ]
                        }
                    ]
                }
            }
        )
    )
    monkeypatch.setattr(cmd_hooks, "_codex_hooks_path", lambda: path)

    assert cmd_hooks._install_codex() == 0

    settings = json.loads(path.read_text())
    entries = settings["hooks"]["SessionStart"]
    assert any(
        entry.get("matcher") == "startup|resume|clear|compact"
        and any(h["command"] == "hc-hook-session-start" for h in entry["hooks"])
        for entry in entries
    )
    assert any(
        any(h["command"] == "keep-me" for h in entry["hooks"])
        for entry in entries
    )


def test_claude_install_replaces_old_narrow_matcher(monkeypatch, tmp_path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    path = project / ".claude" / "settings.local.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {
                            "matcher": "startup|resume",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "hc-hook-session-start",
                                    "shell": "bash",
                                }
                            ],
                        }
                    ]
                }
            }
        )
    )
    monkeypatch.setattr(
        cmd_hooks, "_codex_hooks_path", lambda: tmp_path / "codex-hooks.json"
    )

    assert cmd_hooks._hooks_install(project) == 0

    settings = json.loads(path.read_text())
    entries = settings["hooks"]["SessionStart"]
    assert all(entry["matcher"] != "startup|resume" for entry in entries)
    assert sum(
        h["command"] == "hc-hook-session-start"
        for entry in entries
        for h in entry["hooks"]
    ) == 1


def test_antigravity_install_adds_workspace_hook_and_managed_mcp(monkeypatch, tmp_path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(cmd_hooks, "_codex_hooks_path", lambda: tmp_path / "codex.json")

    assert cmd_hooks._hooks_install(project) == 0

    mcp = json.loads((project / ".agents" / "mcp_config.json").read_text())
    hooks = json.loads((project / ".agents" / "hooks.json").read_text())
    assert hooks["hero-code"]["PreInvocation"][0]["command"] == "hc-hook-antigravity-pre-invocation"
    server = mcp["mcpServers"]["hc"]
    assert server["command"] == "hc-mcp"
    assert server["description"] == cmd_hooks.GEMINI_HC_DESCRIPTION


def test_antigravity_launch_provisioning_is_idempotent_and_preserves_operator_entries(
    tmp_path,
) -> None:
    project = tmp_path / "project"
    agents = project / ".agents"
    agents.mkdir(parents=True)
    (agents / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "operator": {"command": "operator-mcp"},
                    "hc": {"command": "operator-hc"},
                }
            }
        )
    )
    (agents / "hooks.json").write_text(
        json.dumps(
            {
                "operator": {"PreInvocation": [{"command": "operator-hook"}]},
            }
        )
    )

    assert cmd_hooks.ensure_antigravity_workspace(project)
    assert not cmd_hooks.ensure_antigravity_workspace(project)

    mcp = json.loads((agents / "mcp_config.json").read_text())
    hooks = json.loads((agents / "hooks.json").read_text())
    assert mcp["mcpServers"]["hc"] == {"command": "operator-hc"}
    assert mcp["mcpServers"]["operator"] == {"command": "operator-mcp"}
    assert hooks["operator"]["PreInvocation"] == [{"command": "operator-hook"}]
    entries = hooks["hero-code"]["PreInvocation"]
    assert sum(
        entry.get("command") == "hc-hook-antigravity-pre-invocation"
        for entry in entries
    ) == 1


def test_opencode_install_preserves_existing_config(monkeypatch, tmp_path) -> None:
    config = tmp_path / "opencode" / "opencode.json"
    plugin = tmp_path / "opencode" / "plugins" / "hero-code.js"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"theme": "operator-theme"}))
    monkeypatch.setattr(cmd_hooks, "_opencode_paths", lambda: (config, plugin))

    assert cmd_hooks._install_opencode() == 0

    settings = json.loads(config.read_text())
    assert settings["theme"] == "operator-theme"
    assert "mcp" not in settings
    assert "experimental.chat.system.transform" in plugin.read_text()


def test_opencode_install_migrates_legacy_global_mcp(monkeypatch, tmp_path) -> None:
    config = tmp_path / "opencode" / "opencode.json"
    plugin = tmp_path / "opencode" / "plugins" / "hero-code.js"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"theme": "keep", "mcp": {"hc": cmd_hooks._OPENCODE_MCP}}))
    monkeypatch.setattr(cmd_hooks, "_opencode_paths", lambda: (config, plugin))

    assert cmd_hooks._install_opencode() == 0

    assert json.loads(config.read_text()) == {"theme": "keep"}


def test_gemini_install_and_uninstall_preserve_user_owned_mcp(monkeypatch, tmp_path) -> None:
    project = tmp_path / "project"
    gemini = project / ".gemini"
    gemini.mkdir(parents=True)
    (gemini / "settings.json").write_text(
        json.dumps({"mcpServers": {"hc": {"command": "operator-hc"}}})
    )
    monkeypatch.setattr(cmd_hooks, "_codex_hooks_path", lambda: tmp_path / "codex.json")

    assert cmd_hooks._hooks_install(project) == 0
    assert cmd_hooks._hooks_uninstall(project) == 0

    settings = json.loads((gemini / "settings.json").read_text())
    assert settings["mcpServers"]["hc"] == {"command": "operator-hc"}
    assert "hooks" not in settings
