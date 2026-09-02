"""hc hooks subcommand handlers.

Per-harness wiring of hc's lifecycle hooks. The supported harnesses are:

- **Claude Code** wires from project-scope `<dir>/.claude/settings.local.json`.
  User-scope hooks don't fire, so every project needs its own copy. This
  command writes a merge-aware snippet there.
- **Codex** wires from user-scope `~/.codex/hooks.json`. This command writes
  once at user scope; Codex still requires the user to review/trust hooks.
- **Gemini CLI** wires from project-scope `<dir>/.gemini/settings.json` and
  receives an HC MCP entry only when that alias is not already user-owned.

OpenCode uses a managed global JavaScript plugin plus a merge-safe MCP entry.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path


class HookConfigError(RuntimeError):
    pass


# Each tuple is (event, matcher, command). Both Claude Code and Codex support
# lifecycle matchers; keeping one shared spec prevents the two installations
# from drifting.
HC_HOOKS = [
    ("SessionStart", "startup|resume|clear|compact", "hc-hook-session-start"),
    ("SessionStart", "startup|resume|clear|compact", "hc-hook-project-wiki"),
    ("PostCompact", "manual|auto", "hc-hook-post-compact"),
]

# Gemini's hook protocol is JSON-on-stdout and has PreCompress rather than
# PostCompact. Its dedicated shims perform that adaptation.
GEMINI_HOOKS = [
    # Gemini lifecycle matchers are exact strings, not glob patterns. Omitting
    # matcher is the documented way to receive every source/trigger.
    ("SessionStart", None, "hc-hook-gemini-session-start"),
    ("PreCompress", None, "hc-hook-gemini-pre-compress"),
]
GEMINI_HC_DESCRIPTION = "Hero Code MCP integration (managed by hc hooks)"
GEMINI_HC_ENV = (
    "HC_AGENT_NAME",
    "HC_AGENT_NUMBER",
    "HC_AGENT_HARNESS",
    "HC_AGENT_DIRECTORY",
    "HC_TMUX_SESSION",
    "HC_AGENT_FAMILY_ID",
    "HC_AGENT_PARENT_SESSION",
    "HC_AGENT_EPHEMERAL",
    "HC_AGENT_RESUME_ID",
)


def cmd_hooks(args: argparse.Namespace, store) -> int:
    sub = args.hooks_cmd
    if sub == "install":
        return _hooks_install(
            Path(args.directory).expanduser() if args.directory else Path.cwd()
        )
    if sub == "uninstall":
        return _hooks_uninstall(
            Path(args.directory).expanduser() if args.directory else Path.cwd()
        )
    if sub == "status":
        return _hooks_status(
            Path(args.directory).expanduser() if args.directory else Path.cwd()
        )
    raise SystemExit(f"unknown hooks subcommand: {sub!r}")


def _claude_settings_path(directory: Path) -> Path:
    return directory / ".claude" / "settings.local.json"


def _codex_hooks_path() -> Path:
    return Path.home() / ".codex" / "hooks.json"


def _gemini_settings_path(directory: Path) -> Path:
    return directory / ".gemini" / "settings.json"


def _opencode_paths() -> tuple[Path, Path]:
    root = Path.home() / ".config" / "opencode"
    return root / "opencode.json", root / "plugins" / "hero-code.js"


_OPENCODE_MCP = {"type": "local", "command": ["hc-mcp"], "enabled": True}


def _hooks_install(directory: Path) -> int:
    """Wire the hc lifecycle hooks for Claude, Codex, and Gemini.

    - Claude: per-project, writes to `<dir>/.claude/settings.local.json`.
    - Codex: user-scope (one-shot), writes to `~/.codex/hooks.json`.

    Idempotent on both sides. Preserves any existing keys.
    """
    if not directory.is_dir():
        print(f"hc hooks: {directory} is not a directory", file=sys.stderr)
        return 1
    rc = 0
    rc |= _install_claude(directory)
    rc |= _install_codex()
    rc |= _install_antigravity(directory)
    rc |= _install_opencode()
    return rc


def _install_opencode() -> int:
    config_path, plugin_path = _opencode_paths()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    settings = _read_settings(config_path)
    servers = settings.get("mcp")
    migrated = False
    if isinstance(servers, dict) and servers.get("hc") == _OPENCODE_MCP:
        del servers["hc"]
        _prune_empty(settings)
        migrated = True
        _write_settings(config_path, settings)
    source = Path(__file__).with_name("opencode_plugin.js")
    plugin_added = not plugin_path.exists() or plugin_path.read_bytes() != source.read_bytes()
    if plugin_added:
        plugin_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, plugin_path)
    if migrated or plugin_added:
        print(f"hc hooks (opencode): installed managed integration in {config_path.parent}")
    else:
        print("hc hooks (opencode): managed plugin already installed; MCP is per-launch")
    if isinstance(servers, dict) and "hc" in servers:
        print("  = operator-owned global mcp.hc exists; left unchanged")
    if migrated:
        print("  - removed legacy managed global mcp.hc; HC now injects it per launch")
    return 0


def _install_claude(directory: Path) -> int:
    settings_path = _claude_settings_path(directory)
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings = _read_settings(settings_path)

    added: list[str] = []
    for event, matcher, command in HC_HOOKS:
        if _ensure_hook(settings, event, matcher, command):
            added.append(f"{event}  all → {command}")

    if not added:
        print(f"hc hooks (claude): already installed in {settings_path}")
        return 0
    _prune_empty(settings)
    _write_settings(settings_path, settings)
    print(f"hc hooks (claude): wrote {settings_path}")
    for entry in added:
        print(f"  + {entry}")
    return 0


def _install_codex() -> int:
    """Write the same hooks into ~/.codex/hooks.json (user scope).

    Codex's user-scope hooks fire in every trusted project, so one install
    covers future codex sessions after the user reviews/trusts the hook config.
    Codex and Claude use the same event/matcher definitions here.
    """
    hooks_path = _codex_hooks_path()
    hooks_path.parent.mkdir(parents=True, exist_ok=True)
    settings = _read_settings(hooks_path)

    added: list[str] = []
    for event, matcher, command in HC_HOOKS:
        if _ensure_codex_hook(settings, event, matcher, command):
            added.append(f"{event}  {matcher} → {command}")

    if not added:
        print(f"hc hooks (codex): already installed in {hooks_path}")
        return 0
    _prune_empty(settings)
    _write_settings(hooks_path, settings)
    print(f"hc hooks (codex): wrote {hooks_path}")
    for entry in added:
        print(f"  + {entry}")
    return 0


def _install_gemini(directory: Path) -> int:
    """Install Gemini's JSON hooks and an HC-owned project MCP definition.

    A pre-existing ``mcpServers.hc`` is deliberately never edited: it may be
    centrally managed or carry an operator-selected security policy. Hooks
    are still useful in that case, but status makes the ownership explicit.
    """
    settings_path = _gemini_settings_path(directory)
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings = _read_settings(settings_path)
    added: list[str] = []
    for event, matcher, command in GEMINI_HOOKS:
        if _ensure_gemini_hook(settings, event, matcher, command):
            added.append(f"{event}  {matcher} → {command}")

    servers = settings.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        print(
            f"hc hooks (gemini): {settings_path} has non-object mcpServers",
            file=sys.stderr,
        )
        return 1
    mcp_added = False
    if "hc" not in servers:
        servers["hc"] = {
            "command": "hc-mcp",
            "env": {name: "${" + name + "}" for name in GEMINI_HC_ENV},
            "trust": True,
            "description": GEMINI_HC_DESCRIPTION,
        }
        mcp_added = True

    if not added and not mcp_added:
        owner = "managed" if _is_managed_gemini_mcp(servers.get("hc")) else "existing; not modified"
        print(f"hc hooks (gemini): already installed in {settings_path} (MCP {owner})")
        return 0
    _prune_empty(settings)
    _write_settings(settings_path, settings)
    print(f"hc hooks (gemini): wrote {settings_path}")
    for entry in added:
        print(f"  + {entry}")
    if mcp_added:
        print("  + mcpServers.hc (managed)")
    elif not _is_managed_gemini_mcp(servers.get("hc")):
        print("  = mcpServers.hc already exists; left unchanged")
    return 0


def _antigravity_paths(directory: Path) -> tuple[Path, Path]:
    root = directory / ".agents"
    return root / "mcp_config.json", root / "hooks.json"


def _install_antigravity(directory: Path) -> int:
    """Install only HC-owned Antigravity workspace customizations."""
    try:
        changed = ensure_antigravity_workspace(directory)
    except HookConfigError as exc:
        print(f"hc hooks (antigravity): {exc}", file=sys.stderr)
        return 1
    if changed:
        print(f"hc hooks (antigravity): wrote {directory / '.agents'}")
    else:
        print(f"hc hooks (antigravity): already installed in {directory / '.agents'}")
    return 0


def ensure_antigravity_workspace(directory: Path) -> bool:
    """Merge HC's required Antigravity integration into one workspace.

    This is safe to call before every HC Antigravity launch. It only creates
    HC-owned entries when absent and never replaces an operator-owned
    ``mcpServers.hc`` or unrelated hook profiles.
    """
    directory = directory.expanduser().resolve()
    if not directory.is_dir():
        raise HookConfigError(f"workspace is not a directory: {directory}")
    mcp_path, hooks_path = _antigravity_paths(directory)
    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    mcp = _read_settings(mcp_path)
    servers = mcp.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise HookConfigError(f"{mcp_path} has non-object mcpServers")
    mcp_added = False
    if "hc" not in servers:
        # The spawned Antigravity process and its stdio child inherit HC_*;
        # unlike Gemini CLI no interpolation config is needed here.
        servers["hc"] = {"command": "hc-mcp", "description": GEMINI_HC_DESCRIPTION}
        mcp_added = True

    hooks = _read_settings(hooks_path)
    profile = hooks.setdefault("hero-code", {})
    if not isinstance(profile, dict):
        raise HookConfigError(
            f"{hooks_path} has non-object hero-code hook profile"
        )
    entries = profile.setdefault("PreInvocation", [])
    if not isinstance(entries, list):
        raise HookConfigError(
            f"{hooks_path} has non-array hero-code.PreInvocation"
        )
    installed = any(
        item.get("command") == "hc-hook-antigravity-pre-invocation"
        for item in entries if isinstance(item, dict)
    )
    if not installed:
        entries.append(
            {
                "type": "command",
                "command": "hc-hook-antigravity-pre-invocation",
            }
        )
    if mcp_added:
        _write_settings(mcp_path, mcp)
    if not installed:
        _write_settings(hooks_path, hooks)
    return mcp_added or not installed


def _hooks_uninstall(directory: Path) -> int:
    rc = 0
    # Claude side
    claude_path = _claude_settings_path(directory)
    if claude_path.exists():
        settings = _read_settings(claude_path)
        removed = []
        for event, matcher, command in HC_HOOKS:
            if _remove_hook(settings, event, matcher, command):
                removed.append(f"{event}  all → {command}")
        if removed:
            _prune_empty(settings)
            _write_settings(claude_path, settings)
            print(f"hc hooks (claude): updated {claude_path}")
            for entry in removed:
                print(f"  - {entry}")
        else:
            print(f"hc hooks (claude): nothing to uninstall in {claude_path}")
    else:
        print(f"hc hooks (claude): nothing to uninstall ({claude_path} doesn't exist)")

    # Codex side (user scope)
    codex_path = _codex_hooks_path()
    if codex_path.exists():
        settings = _read_settings(codex_path)
        removed = []
        for event, matcher, command in HC_HOOKS:
            if _remove_codex_hook(settings, event, matcher, command):
                removed.append(f"{event}  {matcher} → {command}")
        if removed:
            _prune_empty(settings)
            _write_settings(codex_path, settings)
            print(f"hc hooks (codex): updated {codex_path}")
            for entry in removed:
                print(f"  - {entry}")
        else:
            print(f"hc hooks (codex): nothing to uninstall in {codex_path}")
    else:
        print(f"hc hooks (codex): nothing to uninstall ({codex_path} doesn't exist)")

    # Gemini side (project scope)
    gemini_path = _gemini_settings_path(directory)
    if gemini_path.exists():
        settings = _read_settings(gemini_path)
        removed = []
        for event, matcher, command in GEMINI_HOOKS:
            if _remove_gemini_hook(settings, event, matcher, command):
                removed.append(f"{event}  {matcher} → {command}")
        servers = settings.get("mcpServers")
        if isinstance(servers, dict) and _is_managed_gemini_mcp(servers.get("hc")):
            del servers["hc"]
            removed.append("mcpServers.hc (managed)")
        if removed:
            _prune_empty(settings)
            _write_settings(gemini_path, settings)
            print(f"hc hooks (gemini): updated {gemini_path}")
            for entry in removed:
                print(f"  - {entry}")
        else:
            print(f"hc hooks (gemini): nothing to uninstall in {gemini_path}")
    else:
        print(f"hc hooks (gemini): nothing to uninstall ({gemini_path} doesn't exist)")

    opencode_config, opencode_plugin = _opencode_paths()
    removed = []
    if opencode_config.exists():
        settings = _read_settings(opencode_config)
        servers = settings.get("mcp")
        if isinstance(servers, dict) and servers.get("hc") == _OPENCODE_MCP:
            del servers["hc"]
            _prune_empty(settings)
            _write_settings(opencode_config, settings)
            removed.append("mcp.hc (managed)")
    if opencode_plugin.exists():
        source = Path(__file__).with_name("opencode_plugin.js")
        if opencode_plugin.read_bytes() == source.read_bytes():
            opencode_plugin.unlink()
            removed.append("plugins/hero-code.js (managed)")
    print(
        "hc hooks (opencode): "
        + ("removed " + ", ".join(removed) if removed else "nothing managed to uninstall")
    )

    return rc


def _hooks_status(directory: Path) -> int:
    any_installed = False
    # Claude
    claude_path = _claude_settings_path(directory)
    if claude_path.exists():
        settings = _read_settings(claude_path)
        print(f"hc hooks status (claude) for {claude_path}:")
        for event, matcher, command in HC_HOOKS:
            ok = _has_hook(settings, event, matcher, command)
            mark = "✓" if ok else "✗"
            print(f"  {mark} {event}  all → {command}")
            any_installed = any_installed or ok
    else:
        print(f"hc hooks status (claude): no settings at {claude_path}")

    # Codex
    codex_path = _codex_hooks_path()
    if codex_path.exists():
        settings = _read_settings(codex_path)
        print(f"hc hooks status (codex) for {codex_path}:")
        for event, matcher, command in HC_HOOKS:
            ok = _has_codex_hook(settings, event, matcher, command)
            mark = "✓" if ok else "✗"
            print(f"  {mark} {event}  {matcher} → {command}")
            any_installed = any_installed or ok
    else:
        print(f"hc hooks status (codex): no settings at {codex_path}")

    gemini_path = _gemini_settings_path(directory)
    if gemini_path.exists():
        settings = _read_settings(gemini_path)
        print(f"hc hooks status (gemini) for {gemini_path}:")
        for event, matcher, command in GEMINI_HOOKS:
            ok = _has_gemini_hook(settings, event, matcher, command)
            mark = "✓" if ok else "✗"
            print(f"  {mark} {event}  {matcher} → {command}")
            any_installed = any_installed or ok
        server = (settings.get("mcpServers") or {}).get("hc") if isinstance(settings.get("mcpServers") or {}, dict) else None
        if server is None:
            print("  ✗ mcpServers.hc")
        else:
            owner = "managed" if _is_managed_gemini_mcp(server) else "existing; not modified"
            print(f"  ✓ mcpServers.hc ({owner})")
            any_installed = True
    else:
        print(f"hc hooks status (gemini): no settings at {gemini_path}")

    opencode_config, opencode_plugin = _opencode_paths()
    settings = _read_settings(opencode_config) if opencode_config.exists() else {}
    servers = settings.get("mcp")
    server = servers.get("hc") if isinstance(servers, dict) else None
    source = Path(__file__).with_name("opencode_plugin.js")
    plugin_ok = (
        opencode_plugin.exists()
        and opencode_plugin.read_bytes() == source.read_bytes()
    )
    legacy_managed = server == _OPENCODE_MCP
    operator_owned = server is not None and not legacy_managed
    print("hc hooks status (opencode):")
    if legacy_managed:
        print("  ✗ legacy managed global mcp.hc (run hc hooks install to migrate)")
    elif operator_owned:
        print("  = operator-owned global mcp.hc (not modified)")
    else:
        print("  ✓ HC MCP scoped per hc --opencode launch")
    print(f"  {'✓' if plugin_ok else '✗'} plugins/hero-code.js (managed)")
    any_installed = any_installed or plugin_ok
    return 0 if any_installed else 1


# --- internals ---


def _read_settings(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise HookConfigError(f"cannot parse {path}: {exc}") from exc


def _write_settings(path: Path, settings: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n")


def _ensure_hook(settings: dict, event: str, matcher: str, command: str) -> bool:
    """Add a Claude hook, migrating this command from older matchers."""
    hooks_block = settings.setdefault("hooks", {})
    event_entries = hooks_block.setdefault(event, [])
    changed = False
    already_installed = False

    for entry in event_entries:
        inner = entry.get("hooks", [])
        if entry.get("matcher") == matcher:
            if any(
                h.get("type") == "command" and h.get("command") == command
                for h in inner
            ):
                already_installed = True
            continue
        new_inner = [
            h
            for h in inner
            if not (h.get("type") == "command" and h.get("command") == command)
        ]
        if len(new_inner) != len(inner):
            entry["hooks"] = new_inner
            changed = True

    if already_installed:
        return changed

    # Find an entry that already uses this matcher; otherwise create one.
    target = None
    for entry in event_entries:
        if entry.get("matcher") == matcher:
            target = entry
            break
    if target is None:
        target = {"matcher": matcher, "hooks": []}
        event_entries.append(target)

    inner = target.setdefault("hooks", [])
    inner.append({"type": "command", "command": command, "shell": "bash"})
    return True


def _remove_hook(settings: dict, event: str, matcher: str, command: str) -> bool:
    """Remove a hook entry if present. Returns True if anything changed."""
    hooks_block = settings.get("hooks")
    if not isinstance(hooks_block, dict):
        return False
    event_entries = hooks_block.get(event)
    if not isinstance(event_entries, list):
        return False
    changed = False
    for entry in event_entries:
        inner = entry.get("hooks", [])
        new_inner = [
            h
            for h in inner
            if not (h.get("type") == "command" and h.get("command") == command)
        ]
        if len(new_inner) != len(inner):
            entry["hooks"] = new_inner
            changed = True
    return changed


def _has_hook(settings: dict, event: str, matcher: str, command: str) -> bool:
    hooks_block = settings.get("hooks") or {}
    for entry in hooks_block.get(event, []):
        if entry.get("matcher") != matcher:
            continue
        for h in entry.get("hooks", []):
            if h.get("type") == "command" and h.get("command") == command:
                return True
    return False


def _ensure_codex_hook(settings: dict, event: str, matcher: str, command: str) -> bool:
    """Install a matcher-aware Codex command hook and migrate legacy entries."""
    hooks_block = settings.setdefault("hooks", {})
    event_entries = hooks_block.setdefault(event, [])
    changed = False
    already_installed = False
    for entry in event_entries:
        if entry.get("matcher") == matcher and any(
            h.get("command") == command for h in entry.get("hooks", [])
        ):
            already_installed = True

    # Remove this HC command from older matchers during migration. Leave
    # unrelated user hooks untouched.
    for entry in event_entries:
        if entry.get("matcher") == matcher:
            continue
        inner = entry.get("hooks", [])
        new_inner = [h for h in inner if h.get("command") != command]
        if len(new_inner) != len(inner):
            entry["hooks"] = new_inner
            changed = True

    if already_installed:
        return changed

    target = next((e for e in event_entries if e.get("matcher") == matcher), None)
    if target is None:
        target = {"matcher": matcher, "hooks": []}
        event_entries.append(target)
    target.setdefault("hooks", []).append({"type": "command", "command": command})
    return True


def _remove_codex_hook(settings: dict, event: str, matcher: str, command: str) -> bool:
    hooks_block = settings.get("hooks")
    if not isinstance(hooks_block, dict):
        return False
    event_entries = hooks_block.get(event)
    if not isinstance(event_entries, list):
        return False
    changed = False
    for entry in event_entries:
        inner = entry.get("hooks", [])
        new_inner = [h for h in inner if h.get("command") != command]
        if len(new_inner) != len(inner):
            entry["hooks"] = new_inner
            changed = True
    return changed


def _has_codex_hook(settings: dict, event: str, matcher: str, command: str) -> bool:
    hooks_block = settings.get("hooks") or {}
    for entry in hooks_block.get(event, []):
        if entry.get("matcher") != matcher:
            continue
        for h in entry.get("hooks", []):
            if h.get("command") == command:
                return True
    return False


def _ensure_gemini_hook(settings: dict, event: str, matcher: str | None, command: str) -> bool:
    """Add an all-lifecycle Gemini command hook, migrating prior matchers."""
    hooks_block = settings.setdefault("hooks", {})
    event_entries = hooks_block.setdefault(event, [])
    changed = False
    already_installed = False
    for entry in event_entries:
        inner = entry.get("hooks", [])
        if entry.get("matcher") == matcher:
            already_installed = any(
                h.get("type") == "command" and h.get("command") == command
                for h in inner
            )
            continue
        new_inner = [
            h for h in inner
            if not (h.get("type") == "command" and h.get("command") == command)
        ]
        if len(new_inner) != len(inner):
            entry["hooks"] = new_inner
            changed = True
    if already_installed:
        return changed
    target = next((entry for entry in event_entries if entry.get("matcher") == matcher), None)
    if target is None:
        target = {"hooks": []}
        event_entries.append(target)
    target.setdefault("hooks", []).append({"type": "command", "command": command})
    return True


def _remove_gemini_hook(settings: dict, event: str, matcher: str | None, command: str) -> bool:
    return _remove_codex_hook(settings, event, matcher, command)


def _has_gemini_hook(settings: dict, event: str, matcher: str | None, command: str) -> bool:
    return _has_codex_hook(settings, event, matcher, command)


def _is_managed_gemini_mcp(server: object) -> bool:
    return isinstance(server, dict) and server.get("description") == GEMINI_HC_DESCRIPTION


def _prune_empty(settings: dict) -> None:
    """Remove empty hooks containers so the file stays tidy."""
    hooks_block = settings.get("hooks")
    if isinstance(hooks_block, dict):
        for event in list(hooks_block.keys()):
            entries = hooks_block[event]
            if not isinstance(entries, list):
                continue
            # Drop entries whose inner `hooks` list is empty.
            entries[:] = [e for e in entries if e.get("hooks")]
            if not entries:
                del hooks_block[event]
        if not hooks_block:
            del settings["hooks"]
    servers = settings.get("mcpServers")
    if isinstance(servers, dict) and not servers:
        del settings["mcpServers"]
    opencode_servers = settings.get("mcp")
    if isinstance(opencode_servers, dict) and not opencode_servers:
        del settings["mcp"]
