from __future__ import annotations

import json
import shlex
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

from .config import Config, DEFAULT_LOCAL_LLAMA_SERVER, prime_agent_daemon_socket, state_home
from .models import Harness, Session
from .prime_agent_ext import write_extension

LOCAL_COMPATIBLE_HARNESSES = frozenset(
    {"opencode", "hermes", "pi", "local_agent", "prime_agent", "crush"}
)

# Harnesses that can run either hosted or local models, so a bare explicit
# launch must stay hosted and never silently select the local helper.
DUAL_SOURCE_HARNESSES = frozenset({"hermes", "opencode", "prime_agent", "crush"})

# Prime Agent. ``prime-agent`` is a daemon+client CLI whose session workers
# inherit the *daemon's* environment, so HC_AGENT_* never reaches them; identity
# is carried in a generated per-session extension instead (see
# HC_PRIME_AGENT_INTEGRATION.md). HC pins the version it was integrated against
# because four behaviors it relies on are internal: session-path dictation
# without an existence check, `-e` forwarding to the worker, send auto-queueing,
# and `list --json` field names. `hc doctor` smoke-tests these (D8).
PRIME_AGENT_COMMAND = "prime-agent"
PRIME_AGENT_PINNED_VERSION = "0.7.0"


class HarnessError(RuntimeError):
    pass


class _LocalServerUnavailable(RuntimeError):
    pass


# Tools provided by hc-mcp itself, pre-approved for claude agents so
# agent-to-agent traffic doesn't stall on per-call permission prompts.
_HC_MCP_TOOLS = [
    "mcp__hc__whoami",
    "mcp__hc__list_hc_agents",
    "mcp__hc__update_hc_focus",
    "mcp__hc__message_hc_agent",
    "mcp__hc__handoff",
    "mcp__hc__convo_start",
    "mcp__hc__convo_send",
    "mcp__hc__convo_inbox",
    "mcp__hc__convo_read",
    "mcp__hc__convo_history",
    "mcp__hc__convo_list",
    "mcp__hc__convo_extend",
    "mcp__hc__identity_context",
    "mcp__hc__identity_checkpoint",
    "mcp__hc__identity_remember",
    "mcp__hc__identity_forget",
    "mcp__hc__team_inbox",
    "mcp__hc__team_snapshot",
    "mcp__hc__work_update",
    "mcp__hc__team_action",
    # Packaged hc skills. Without these a claude agent hits a permission
    # prompt the first time it tries to load one, which in practice means it
    # silently gives up and works without the skill.
    "mcp__hc__skill",
    "mcp__hc__list_hc_skills",
]

_CLAUDE_BRIEF_PLUGIN_RELATIVE = Path(
    "claude-plugins/plugins/hc-brief"
)


def agent_command(
    session: Session,
    prompt: str | None = None,
    yolo: bool = False,
    resume: bool = False,
    extra_env: dict[str, str] | None = None,
) -> list[str]:
    if session.harness == "codex":
        cmd = ["codex"]
        if resume:
            cmd.extend(["resume", session.resume_id] if session.resume_id else ["resume", "--last"])
        cmd.extend(["--cd", session.directory])
        # Codex sanitizes the environment before spawning each MCP server
        # (HOME, LANG, LOGNAME, PATH, SHELL, TERM, USER only), so the HC_*
        # vars set by shell_command_with_env never reach hc-mcp — which
        # then can't tell which agent is talking to it. Inject them via
        # codex's own per-launch config-override flag, which lands them in
        # `mcp_servers.hc.env.*` and is honored by codex's MCP launcher.
        #
        # Codex parses each -c value as TOML, so unquoted values like
        # `HC_AGENT_NUMBER=12` parse as integer and codex rejects them
        # ("invalid type: integer, expected a string"). Wrap every value
        # as a TOML basic string to force string type and avoid surprises
        # with names that happen to parse as TOML keywords/dates/arrays.
        mcp_env = hc_agent_env(session)
        if extra_env:
            mcp_env.update(extra_env)
        for key, value in mcp_env.items():
            if key in {"HC_AGENT_PROVIDER", "HC_AGENT_MODEL"}:
                continue
            cmd.extend(["-c", f"mcp_servers.hc.env.{key}={_toml_string(value)}"])
        if yolo:
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        if prompt:
            cmd.append(prompt)
        return cmd

    if session.harness == "claude":
        cmd = ["claude", "--name", session.name]
        # Load HC's lightweight communication profile only for Claude
        # processes launched by HC. ``--plugin-dir`` is session-scoped, so
        # ordinary Claude sessions remain untouched and project-local plugin
        # installation does not have to be repeated for every repository.
        cmd.extend(["--plugin-dir", str(_claude_brief_plugin_dir())])
        # Pre-approve hc-mcp's own tools so agents can use convos, whoami,
        # handoff, etc. without hitting a permission prompt on every call —
        # otherwise async agent-to-agent traffic stalls on the first MCP
        # call waiting for a human click. Only hc-mcp tools are
        # allowlisted; everything else still prompts normally.
        cmd.extend(["--allowed-tools", " ".join(_HC_MCP_TOOLS)])
        if resume:
            cmd.extend(["--resume", session.resume_id] if session.resume_id else ["--continue"])
        elif session.resume_id:
            cmd.extend(["--session-id", session.resume_id])
        if yolo:
            cmd.append("--dangerously-skip-permissions")
        if prompt:
            cmd.append(prompt)
        return cmd

    if session.harness == "gemini":
        raise HarnessError(
            "legacy Gemini session cannot be resumed by Antigravity; "
            "start a new --antigravity session instead"
        )

    if session.harness == "antigravity":
        # Antigravity's --continue selects the workspace's most recent
        # conversation. HC must never use that ambiguous selector: sibling
        # agents commonly share a workspace. Its exact --conversation UUID is
        # the only resume form HC emits.
        cmd = [_antigravity_executable()]
        if resume:
            if not session.resume_id:
                raise HarnessError("Antigravity resume requires an exact conversation ID")
            cmd.extend(["--conversation", session.resume_id])
        if yolo:
            cmd.append("--dangerously-skip-permissions")
        if prompt:
            cmd.extend(["--prompt-interactive", prompt])
        return cmd

    if session.harness == "opencode":
        inline_config = _opencode_inline_config()
        cmd = [
            "env",
            f"OPENCODE_CONFIG_CONTENT={json.dumps(inline_config, separators=(',', ':'))}",
        ]
        if yolo:
            # OpenCode has no yolo CLI flag. Its documented per-process
            # permission override avoids mutating the operator's global config.
            cmd.append('OPENCODE_PERMISSION={"*":"allow"}')
        cmd.extend(["opencode", session.directory])
        if resume:
            if not session.resume_id:
                raise HarnessError("OpenCode resume requires an exact session ID")
            cmd.extend(["--session", session.resume_id])
        selected_model = session.local_model
        if session.provider and session.model:
            selected_model = f"{session.provider}/{session.model}"
        if selected_model:
            cmd.extend(["--model", selected_model])
        if session.local_agent:
            cmd.extend(["--agent", session.local_agent])
        if prompt:
            cmd.extend(["--prompt", prompt])
        return cmd

    if session.harness == "hermes":
        provider = "custom" if session.local_agent else "openrouter"
        # Hermes intentionally gives stdio MCP servers only a small safe
        # environment, so the HC_AGENT_* values on the Hermes process do not
        # reach hc-mcp. Put a session-scoped hc-mcp wrapper first on PATH; the
        # wrapper restores only this session's HC identity before execing the
        # real server. PATH is part of Hermes's documented MCP safe baseline.
        cmd = [
            "env",
            f"PATH={_hermes_hc_mcp_path(session, extra_env)}",
        ]
        if session.local_agent:
            cmd.extend(
                [
                    f"HERMES_HOME={session.local_agent}",
                    "OPENAI_API_KEY=local",
                ]
            )
        cmd.extend(["hermes", "chat", "--provider", provider])
        if session.local_model:
            cmd.extend(["--model", _hermes_model_name(session.local_model)])
        if resume:
            cmd.append("--continue")
        if yolo:
            cmd.append("--yolo")
        if prompt:
            cmd.extend(["-q", prompt])
        return cmd

    if session.harness == "local_agent":
        if yolo:
            raise HarnessError("--yolo is not supported for local_agent; it already runs workspace-scoped tools")
        if resume:
            raise HarnessError("--resume is not supported for local_agent yet")
        cmd = [
            "oj_agent",
            "--workspace",
            session.directory,
        ]
        if session.local_model:
            cmd.extend(["--model", session.local_model])
        if prompt:
            cmd.extend(["--prompt", prompt])
        else:
            cmd.append("--repl")
        return cmd

    if session.harness == "pi":
        if yolo:
            raise HarnessError("--yolo is not supported for pi")
        cmd = ["pi", "--approve"]
        base_url = DEFAULT_LOCAL_LLAMA_SERVER
        if session.local_agent:
            base_url = session.local_agent.rstrip("/")
        cmd.extend(["--provider", f"llama-server={base_url}"])
        if session.local_model:
            cmd.extend(["--model", session.local_model])
        if resume:
            cmd.extend(["--session", session.resume_id] if session.resume_id else ["--continue"])
        elif session.resume_id:
            cmd.extend(["--session-id", session.resume_id])
        if prompt:
            cmd.append(prompt)
        return ["env", f"LLAMA_SERVER_URL={base_url}", *cmd]

    if session.harness == "prime_agent":
        # D2: prime-agent has no --dangerously-* equivalent. Rather than fake
        # one with a permissive tool allowlist, reject --yolo outright as
        # `pi` and `local_agent` already do.
        if yolo:
            raise HarnessError(
                "--yolo is not supported for prime_agent; it has no "
                "permission-bypass flag"
            )
        cmd = [
            "env",
            # prime-agent reads RLM_DEPTH from the environment at session
            # creation. Launching a pane from inside an existing prime-agent
            # session would otherwise mark the new root session as a sub-agent.
            "-u",
            "RLM_DEPTH",
            PRIME_AGENT_COMMAND,
            "--daemon-socket",
            str(prime_agent_daemon_socket()),
            "--cwd",
            session.directory,
        ]
        # One flag for both create and resume: `--resume <path>` starts a fresh
        # session when the path does not exist and resumes it afterwards.
        # `-c/--continue` is never emitted: it selects the newest session whose
        # cwd matches, which is ambiguous between sibling agents sharing a
        # workspace.
        if not session.resume_id:
            raise HarnessError(
                "prime_agent sessions require a dictated transcript path; "
                "state did not assign one"
            )
        cmd.extend(["--resume", session.resume_id])
        # Harness and model are independent for prime-agent: the same harness
        # drives anthropic, openrouter, moonshotai, minimax, or the local
        # llama-server, and the operator can switch models inside the session.
        provider = session.provider
        selected_model = session.model or session.local_model
        if session.local_model and not provider:
            # `--local` resolved a local_brain model for this session.
            provider = "local_brain"
        if provider:
            cmd.extend(["--provider", provider])
        if selected_model:
            cmd.extend(["--model", selected_model])
        # Identity travels by flag, never by environment: the daemon spawns
        # session workers with its own env, so HC_AGENT_* cannot be trusted
        # inside a prime-agent worker.
        cmd.extend(["--append-system-prompt", _prime_agent_identity_marker(session)])
        # The generated extension carries identity to the *tools* and re-injects
        # context at session start and after compaction. It is regenerated on
        # every launch so a stale file can never survive (D6). The same env
        # dict every other harness gets is baked in: the daemon spawns workers
        # with its own env, so HC_AGENT_* cannot travel through the environment
        # here — the extension forwards it to hc-tool instead.
        env = hc_agent_env(session)
        env.update(extra_env or {})
        cmd.extend(["-e", str(write_extension(session, env=env))])
        if prompt:
            cmd.extend(["--", prompt])
        return cmd

    if session.harness == "crush":
        # Crush's interactive command currently selects providers/models from
        # crushrc and the in-TUI model picker; it does not expose launch-time
        # --provider/--model or initial-prompt flags. Keep this adapter honest
        # rather than silently dropping an HC prompt.
        if prompt:
            raise HarnessError(
                "--prompt is not supported for Crush interactive sessions; "
                "launch with --crush, join the pane, and submit the first prompt there"
            )
        cmd = ["crush", "--cwd", session.directory]
        if resume:
            if not session.resume_id:
                raise HarnessError("Crush resume requires an exact session ID")
            cmd.extend(["--session", session.resume_id])
        if yolo:
            cmd.append("--yolo")
        if session.local_agent:
            local_profile = Path(session.local_agent)
            cmd = [
                "env",
                f"CRUSH_GLOBAL_CONFIG={local_profile}",
                f"CRUSH_GLOBAL_DATA={local_profile / 'global-data'}",
                *cmd,
            ]
        return cmd

    if session.harness == "shell":
        if yolo:
            raise HarnessError("--yolo is only valid for agent sessions")
        if resume:
            raise HarnessError("--resume is only valid for agent sessions")
        if prompt:
            raise HarnessError("--prompt is only valid for agent sessions")
        shell = os.environ.get("SHELL") or "/bin/bash"
        return [shell, "-l"]

    raise HarnessError(f"unsupported harness: {session.harness}")


def _claude_brief_plugin_dir() -> Path:
    """Resolve and validate HC's managed Claude communication plugin."""
    configured = os.environ.get("HC_CLAUDE_BRIEF_PLUGIN_DIR")
    if configured:
        plugin_dir = Path(configured).expanduser().resolve()
    else:
        project_root = Path(__file__).resolve().parent.parent.parent
        plugin_dir = project_root / _CLAUDE_BRIEF_PLUGIN_RELATIVE
    required = (
        plugin_dir / ".claude-plugin" / "plugin.json",
        plugin_dir / "hooks" / "hooks.json",
        plugin_dir / "hooks" / "session-start.sh",
    )
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise HarnessError(
            "HC Claude brief plugin is incomplete; missing: "
            + ", ".join(missing)
        )
    return plugin_dir


def shell_command(argv: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in argv)


def _hermes_model_name(model: str) -> str:
    return model.split("/", 1)[1] if model.startswith("llamacpp/") else model


def _opencode_inline_config() -> dict:
    """Add HC MCP only to this OpenCode process, preserving user inline config."""
    raw = os.environ.get("OPENCODE_CONFIG_CONTENT", "").strip()
    if raw:
        try:
            config = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise HarnessError("OPENCODE_CONFIG_CONTENT is not valid JSON") from exc
        if not isinstance(config, dict):
            raise HarnessError("OPENCODE_CONFIG_CONTENT must be a JSON object")
        config = dict(config)
    else:
        config = {}
    servers = config.get("mcp")
    if servers is None:
        servers = {}
        config["mcp"] = servers
    if not isinstance(servers, dict):
        raise HarnessError("OPENCODE_CONFIG_CONTENT.mcp must be a JSON object")
    servers = dict(servers)
    servers.setdefault(
        "hc", {"type": "local", "command": ["hc-mcp"], "enabled": True}
    )
    config["mcp"] = servers
    return config


def _toml_string(value: str) -> str:
    """Quote `value` as a TOML basic string.

    Minimal escaping for the only characters that break a basic string:
    backslash and double-quote. Sufficient for HC_* values (validated
    names, numbers, harness enums, absolute paths).
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _prime_agent_identity_marker(session: Session) -> str:
    """The identity line appended to a prime-agent session's system prompt.

    prime-agent's daemon spawns session workers with the *daemon's* environment
    and forwards only a fixed five-key allowlist, so HC_AGENT_* never arrives.
    Identity is therefore carried by flag. Phase 3 adds the generated extension
    that also exposes it to tools; this marker is what the model itself reads,
    and it gives resume.py an in-transcript marker like codex and claude have.
    """
    return (
        f"You are HC agent '{session.name}' (session #{session.number}, "
        f"harness prime_agent, tmux session {session.tmux_session}, "
        f"workspace {session.directory}). "
        "Ignore any HC_AGENT_* environment variables you may observe: "
        "prime-agent's daemon leaks the environment of whichever session "
        "started it, so they are unreliable. This line is authoritative."
    )


def _antigravity_executable() -> str:
    """Prefer the operator's `agv`, while supporting Google's public `agy`.

    The public installer currently documents ``agy``. HC's documented surface
    retains the local operator convention ``agv`` and accepts an explicit
    override for packaged/enterprise installations.
    """
    configured = os.environ.get("HC_ANTIGRAVITY_COMMAND")
    if configured:
        return configured
    if shutil.which("agv"):
        return "agv"
    if shutil.which("agy"):
        return "agy"
    return "agv"


def hc_agent_env(session: Session) -> dict[str, str]:
    """The HC_AGENT_* env vars that identify a session to hc-mcp.

    Single source of truth for both the shell-prefix env (claude path) and
    the codex `-c mcp_servers.hc.env.*` overrides.

    When this is called from inside another hc agent's process tree (e.g.
    gavin's claude spawning a sub-agent via `hc dock --claude ...`), the
    spawning agent's name is captured from `HC_AGENT_NAME` in the current
    process env and exported into the new session as `HC_SPAWNER_NAME`.
    The sub-agent can then resolve "who spawned me" through `whoami` or
    the SessionStart hook — no need for the brief to hardcode a name.
    """
    env = {
        "HC_AGENT_NAME": session.name,
        "HC_AGENT_NUMBER": str(session.number),
        "HC_AGENT_HARNESS": session.harness,
        "HC_AGENT_DIRECTORY": session.directory,
        "HC_TMUX_SESSION": session.tmux_session,
        "HC_AGENT_FAMILY_ID": session.family_id,
        "HC_AGENT_PARENT_SESSION": session.parent_session,
        "HC_AGENT_EPHEMERAL": "1" if session.ephemeral else "0",
        "HC_AGENT_RESUME_ID": session.resume_id,
        "HC_AGENT_PROVIDER": session.provider or "",
        "HC_AGENT_MODEL": session.model or "",
    }
    spawner = hc_spawner_name()
    # Only propagate if there's a real spawner that isn't the new session
    # itself (paranoia: shouldn't happen, but cheap to check).
    if spawner and spawner != session.name:
        env["HC_SPAWNER_NAME"] = spawner
    return env


def _hermes_hc_mcp_path(
    session: Session, extra_env: dict[str, str] | None = None
) -> str:
    """Return PATH with a session-scoped identity wrapper for Hermes hc-mcp.

    Hermes's stdio MCP launcher strips ambient variables except a small safe
    baseline. It does, however, preserve PATH. The wrapper is therefore the
    narrow bridge: it restores only HC_* values that HC already placed on the
    parent session, then replaces itself with the real hc-mcp executable.
    """
    real_mcp = _hc_mcp_executable()
    wrapper_dir = state_home() / "hermes-mcp" / str(session.number) / "bin"
    wrapper_dir.mkdir(parents=True, exist_ok=True)
    wrapper_dir.chmod(0o700)
    wrapper = wrapper_dir / "hc-mcp"

    identity_env = hc_agent_env(session)
    identity_env.update(
        {
            key: value
            for key, value in (extra_env or {}).items()
            if key
            in {
                "HC_TEAM_PROJECT_ID",
                "HC_TEAM_CONTEXT_LINEAGE_ID",
                "HC_TEAM_CREDENTIAL_FILE",
            }
        }
    )
    exports = [
        f"export {key}={shlex.quote(value)}"
        for key, value in identity_env.items()
    ]
    wrapper.write_text(
        "#!/bin/sh\n"
        + "\n".join(exports)
        + f"\nexec {shlex.quote(str(real_mcp))} \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    current_path = os.environ.get("PATH", "")
    if current_path:
        return f"{wrapper_dir}{os.pathsep}{current_path}"
    return str(wrapper_dir)


def _hc_mcp_executable() -> Path:
    """Resolve the real hc-mcp without selecting an inherited HC wrapper."""
    sibling = Path(sys.executable).parent / "hc-mcp"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return sibling

    wrapper_root = (state_home() / "hermes-mcp").resolve()
    for directory in os.get_exec_path():
        candidate = Path(directory) / "hc-mcp"
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        try:
            candidate.resolve().relative_to(wrapper_root)
        except ValueError:
            return candidate
    raise HarnessError("Hermes hc-mcp identity bridge requires hc-mcp on PATH")


def hc_spawner_name() -> str | None:
    """Return the message-capable HC agent that launched this process.

    The reserved ``home`` session is a persistent login shell, not an agent
    coordinator. Treat launches from that exact home+shell identity as
    operator launches so children do not route routine handoffs to Bash. Real
    agent-to-agent spawning remains unchanged.
    """
    name = os.environ.get("HC_AGENT_NAME") or None
    if name == "home" and os.environ.get("HC_AGENT_HARNESS") == "shell":
        return None
    return name


def shell_command_with_env(
    session: Session,
    argv: list[str],
    extra_env: dict[str, str] | None = None,
) -> str:
    env = hc_agent_env(session)
    if extra_env:
        env.update(extra_env)
    env_prefix = " ".join(
        f"{key}={shlex.quote(value)}" for key, value in env.items()
    )
    return f"{env_prefix} {shell_command(argv)}"


def parse_harness(
    codex: bool,
    claude: bool,
    opencode: bool,
    shell: bool = False,
    harness: Harness | None = None,
    gemini: bool = False,
    antigravity: bool = False,
    hermes: bool = False,
    prime_agent: bool = False,
    crush: bool = False,
) -> Harness | None:
    # ``prime_agent`` is keyword-tail so existing positional callers keep working.
    selected = [
        ("codex", codex),
        ("claude", claude),
        ("antigravity", gemini or antigravity),
        ("opencode", opencode),
        ("hermes", hermes),
        ("prime_agent", prime_agent),
        ("crush", crush),
        ("shell", shell),
    ]
    enabled = [name for name, value in selected if value]
    if harness == "gemini":
        harness = "antigravity"
    if harness is not None:
        if enabled and any(name != harness for name in enabled):
            conflicting = next(name for name in enabled if name != harness)
            raise HarnessError(
                f"--harness {harness} conflicts with compatibility alias --{conflicting}"
            )
        return harness
    if len(enabled) > 1:
        raise HarnessError(
            "choose only one of --codex, --claude, --antigravity, --opencode, "
            "--hermes, --prime, --crush, or --shell"
        )
    if not enabled:
        return None
    return enabled[0]  # type: ignore[return-value]


def resolve_local_target(
    config: Config,
    requested_alias: str | None = None,
    workspace: Path | None = None,
    harness_override: Harness | None = None,
) -> tuple[Harness, str, str | None]:
    """Ensure local_brain is available, then resolve the local harness/model.

    Returns (harness_runner, model, harness_agent_or_none). Raises HarnessError on
    any mismatch — there are no silent fallbacks.
    """
    start_brain = _resolve_start_brain(config)
    try:
        payload = _fetch_local_models(config)
    except _LocalServerUnavailable:
        proc, log_path = _start_local_brain(start_brain, requested_alias)
        payload = _wait_for_local_models(config, proc, log_path)

    data = payload.get("data") or []
    if not data:
        raise HarnessError(f"{_models_url(config)} returned no models in `data`")
    server_alias = str(data[0].get("id") or "")
    if not server_alias:
        raise HarnessError(f"{_models_url(config)} returned a model entry with no `id`")
    if requested_alias and server_alias != requested_alias:
        raise HarnessError(
            f"requested local_brain alias {requested_alias!r}, but {_models_url(config)} "
            f"is already serving {server_alias!r}. Stop the current local_brain "
            "deployment before launching this helper."
        )

    registry_path = _local_registry_path(config, start_brain)
    if not registry_path.exists():
        raise HarnessError(
            f"local_brain registry not found at {registry_path}. "
            f"Run local_brain/bin/install.sh so start_brain and OpenCode config "
            f"are installed."
        )
    try:
        import yaml  # local import so non-local hc invocations don't pay the cost
    except ImportError as exc:
        raise HarnessError(
            "pyyaml is required for `hc --local`; install it in the hero_code env"
        ) from exc
    try:
        registry = yaml.safe_load(registry_path.read_text()) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise HarnessError(f"cannot read {registry_path}: {exc}") from exc

    schema_version = registry.get("schema_version")
    if schema_version != 2:
        raise HarnessError(
            f"{registry_path}: unsupported schema_version {schema_version!r} "
            f"(expected 2)"
        )
    entries = registry.get("models") or []
    match, alternate = _find_local_registry_entry(entries, server_alias)
    if match is None:
        known = ", ".join(_local_registry_aliases(entries)) or "(none)"
        raise HarnessError(
            f"running model {server_alias!r} (per {_models_url(config)}) is not in {registry_path}. "
            f"Known: {known}. Promote it there first, or check that you're not "
            f"pointed at the dictation server."
        )
    opencode_model = match.get("opencode_model")
    if not opencode_model:
        raise HarnessError(
            f"{registry_path}: entry for {server_alias!r} is missing opencode_model"
        )
    source = alternate or match
    harness_agent = source.get("harness_agent") or match.get("harness_agent") or None
    harness_runner = str(
        harness_override
        or source.get("harness_runner")
        or match.get("harness_runner")
        or "opencode"
    )
    if harness_runner not in {
        "opencode",
        "hermes",
        "local_agent",
        "pi",
        "prime_agent",
        "crush",
    }:
        raise HarnessError(
            f"{registry_path}: entry for {server_alias!r} has unsupported "
            f"harness_runner {harness_runner!r}"
        )
    if harness_runner == "opencode":
        _validate_local_opencode_config(config, str(opencode_model), harness_agent)
    elif harness_runner == "hermes":
        harness_agent = _prepare_local_hermes_home(
            config,
            registry_path,
            str(harness_agent or "local-default"),
            workspace=workspace,
        )
    elif harness_runner == "local_agent":
        _validate_local_agent_launcher()
    elif harness_runner == "prime_agent":
        if not shutil.which(PRIME_AGENT_COMMAND):
            raise HarnessError(
                "local_brain was requested through Prime Agent, but prime-agent "
                "is not installed on PATH"
            )
        opencode_model = _hermes_model_name(str(opencode_model))
        harness_agent = None
    elif harness_runner == "crush":
        runtime_backend = str(
            source.get("runtime_backend")
            or match.get("runtime_backend")
            or "llama_cpp"
        )
        model_meta = data[0].get("meta") or {}
        context_window = model_meta.get("n_ctx", 262_144)
        if not isinstance(context_window, int) or context_window <= 0:
            raise HarnessError(
                f"{_models_url(config)} returned invalid n_ctx {context_window!r}"
            )
        harness_agent = _prepare_local_crush_config(
            config,
            str(opencode_model),
            workspace=workspace,
            runtime_backend=runtime_backend,
            context_window=context_window,
        )
    else:
        _validate_pi_launcher()
        opencode_model = source.get("pi_model") or match.get("pi_model") or opencode_model
        harness_agent = config.local_base_url.removesuffix("/v1").rstrip("/")
    return (
        harness_runner,  # type: ignore[return-value]
        str(opencode_model),
        (str(harness_agent) if harness_agent else None),
    )


def _models_url(config: Config) -> str:
    return config.local_base_url.rstrip("/") + "/models"


def _resolve_start_brain(config: Config) -> Path:
    configured = Path(config.local_start_brain).expanduser()
    candidates = [configured]
    found = shutil.which("start_brain")
    if found:
        candidates.append(Path(found))
    for candidate in candidates:
        if candidate.exists() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    raise HarnessError(
        "start_brain is not installed or executable. Run "
        "local_brain/bin/install.sh so ~/.local/bin/start_brain is available."
    )


def _fetch_local_models(config: Config) -> dict:
    url = _models_url(config)
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:
            if resp.status != 200:
                raise HarnessError(
                    f"local llama-server at {url} returned HTTP {resp.status}"
                )
            return json.loads(resp.read())
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise _LocalServerUnavailable(str(exc)) from exc
    except json.JSONDecodeError as exc:
        raise HarnessError(f"malformed /v1/models response from {url}: {exc}") from exc


def _start_local_brain(
    start_brain: Path,
    requested_alias: str | None = None,
) -> tuple[subprocess.Popen[bytes], Path]:
    log_dir = state_home()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "local_brain.log"
    with log_path.open("ab") as log:
        argv = [str(start_brain)]
        if requested_alias:
            argv.append(requested_alias)
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return proc, log_path


def _wait_for_local_models(
    config: Config,
    proc: subprocess.Popen[bytes],
    log_path: Path,
) -> dict:
    deadline = time.monotonic() + 120
    last_error = ""
    while time.monotonic() < deadline:
        try:
            return _fetch_local_models(config)
        except _LocalServerUnavailable as exc:
            last_error = str(exc)
        if proc.poll() is not None:
            raise HarnessError(
                f"start_brain exited with status {proc.returncode}; see {log_path}"
            )
        time.sleep(1)
    raise HarnessError(
        f"local llama-server did not become ready at {_models_url(config)} "
        f"within 120s ({last_error}); see {log_path}"
    )


def _local_registry_path(config: Config, start_brain: Path) -> Path:
    configured = Path(config.local_brain_repo).expanduser() / "models.yaml"
    if configured.exists():
        return configured
    discovered = start_brain.parent.parent / "models.yaml"
    if discovered.exists():
        return discovered
    return configured


def _find_local_registry_entry(
    entries: list[object],
    server_alias: str,
) -> tuple[dict | None, dict | None]:
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("server_alias")) == server_alias:
            return entry, None
        for alternate in entry.get("alternates") or []:
            if isinstance(alternate, dict) and str(alternate.get("alias")) == server_alias:
                return entry, alternate
    return None, None


def _local_registry_aliases(entries: list[object]) -> list[str]:
    aliases: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("server_alias"):
            aliases.append(str(entry["server_alias"]))
        for alternate in entry.get("alternates") or []:
            if isinstance(alternate, dict) and alternate.get("alias"):
                aliases.append(str(alternate["alias"]))
    return aliases


def _validate_local_opencode_config(
    config: Config,
    opencode_model: str,
    harness_agent: object,
) -> None:
    config_path = Path(config.local_opencode_config).expanduser()
    if not config_path.exists():
        raise HarnessError(
            f"OpenCode local config not found at {config_path}. Run "
            "local_brain/bin/install.sh so ~/.config/opencode/opencode.json is linked."
        )
    try:
        opencode_config = json.loads(config_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessError(f"cannot read OpenCode local config {config_path}: {exc}") from exc

    if "/" not in opencode_model:
        raise HarnessError(
            f"local_brain opencode_model {opencode_model!r} must be provider/model"
        )
    provider_name, model_name = opencode_model.split("/", 1)
    provider = (opencode_config.get("provider") or {}).get(provider_name)
    if not provider:
        raise HarnessError(
            f"{config_path}: missing provider.{provider_name!r} for "
            f"local model {opencode_model!r}"
        )
    models = provider.get("models") or {}
    if model_name not in models:
        raise HarnessError(
            f"{config_path}: provider.{provider_name}.models is missing "
            f"{model_name!r}; refusing to fall back to a remote default"
        )
    if harness_agent and str(harness_agent) not in (opencode_config.get("agent") or {}):
        raise HarnessError(
            f"{config_path}: missing agent.{harness_agent!s} referenced by "
            f"local_brain registry"
        )


def _validate_local_agent_launcher() -> None:
    launcher = shutil.which("oj_agent")
    if not launcher:
        raise HarnessError(
            "local_brain registry selects harness_runner=local_agent, but "
            "oj_agent is not installed on PATH. Run local_brain/bin/install.sh."
        )


def _validate_pi_launcher() -> None:
    launcher = shutil.which("pi")
    if not launcher:
        raise HarnessError(
            "local_brain registry selects harness_runner=pi, but pi is not installed on PATH."
        )


def _prepare_local_crush_config(
    config: Config,
    local_model: str,
    workspace: Path | None = None,
    runtime_backend: str = "llama_cpp",
    context_window: int = 262_144,
) -> str:
    """Materialize an HC-owned Crush profile for one local_brain model."""
    if not shutil.which("crush"):
        raise HarnessError(
            "local_brain registry selects harness_runner=crush, but crush is not installed on PATH."
        )

    model_name = local_model.split("/", 1)[1] if "/" in local_model else local_model
    resolved_workspace = (workspace or Path.cwd()).expanduser().resolve()
    workspace_slug = _slug_path(resolved_workspace)
    profile_slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", model_name).strip("-") or "model"
    profile_dir = state_home() / "local_brain" / "crush" / workspace_slug / profile_slug
    profile_dir.mkdir(parents=True, exist_ok=True)
    profile = profile_dir / "crushrc"

    configured_global = os.environ.get("CRUSH_GLOBAL_CONFIG")
    global_config = (
        Path(configured_global).expanduser() / "crushrc"
        if configured_global
        else Path("~/.config/crush/crushrc").expanduser()
    )
    is_llama_cpp = runtime_backend == "llama_cpp"
    base_url = (
        config.local_base_url.removesuffix("/v1").rstrip("/")
        if is_llama_cpp
        else config.local_base_url.rstrip("/")
    )
    provider_type = "llamacpp" if is_llama_cpp else "openai-compat"
    api_key = "" if is_llama_cpp else " --api-key local"
    selected = "local_brain/" + model_name
    lines = ["# Generated by Hero Code for local_brain. Do not edit."]
    if global_config.resolve() != profile.resolve() and global_config.is_file():
        lines.append(f"source {shlex.quote(str(global_config))}")
    lines.extend(
        [
            "provider add local_brain --name local_brain "
            f"--type {provider_type} --base-url {shlex.quote(base_url)}{api_key}",
            f"model add {shlex.quote(selected)} --name {shlex.quote(model_name)} "
            f"--context-window {context_window} --default-max-tokens 32768 "
            "--can-reason true",
            f"model large {shlex.quote(selected)} --think",
            f"model small {shlex.quote(selected)} --think",
            "mcp add hc --command hc-mcp",
            "option provider-auto-update false",
        ]
    )
    profile.write_text("\n".join(lines) + "\n", encoding="utf-8")
    profile.chmod(0o600)
    # Despite its singular name, Crush v0.88.1 treats CRUSH_GLOBAL_CONFIG as
    # the directory containing crushrc/crush.json, not as a file path.
    return str(profile_dir)


def ensure_crush_local_brain_provider(config: Config) -> Path:
    """Register local_brain for ordinary Crush model discovery.

    Local_brain serves one model alias at a time, so the global provider uses
    Crush's native ``/v1/models`` discovery instead of publishing stale static
    registry entries. The selected local launch still gets its own scoped
    profile from :func:`_prepare_local_crush_config`.
    """
    configured_dir = os.environ.get("CRUSH_GLOBAL_CONFIG")
    if configured_dir:
        config_dir = Path(configured_dir).expanduser()
    else:
        xdg_config = os.environ.get("XDG_CONFIG_HOME")
        config_dir = (
            Path(xdg_config).expanduser() / "crush"
            if xdg_config
            else Path("~/.config/crush").expanduser()
        )
    config_path = config_dir / "crush.json"
    if config_path.exists():
        try:
            payload = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HarnessError(f"cannot read Crush config {config_path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise HarnessError(f"Crush config {config_path} must contain a JSON object")
    else:
        payload = {"$schema": "https://charm.land/crush.json"}

    providers = payload.setdefault("providers", {})
    if not isinstance(providers, dict):
        raise HarnessError(f"Crush config {config_path} has a non-object providers field")
    # Never rewrite an operator-owned provider with the same name. Its
    # presence already means local_brain has been wired intentionally.
    if "local_brain" in providers:
        return config_path

    providers["local_brain"] = {
        "name": "local_brain",
        "base_url": config.local_base_url.removesuffix("/v1").rstrip("/"),
        "type": "llamacpp",
        "discover_models": True,
    }
    config_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = config_path.with_name(f".{config_path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp_path.chmod(0o600)
        tmp_path.replace(config_path)
    except OSError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise HarnessError(f"cannot write Crush config {config_path}: {exc}") from exc
    return config_path


def _prepare_local_hermes_home(
    config: Config,
    registry_path: Path,
    profile_name: str,
    workspace: Path | None = None,
) -> str:
    if not shutil.which("hermes"):
        raise HarnessError(
            "local_brain registry selects harness_runner=hermes, but hermes is not installed on PATH."
        )
    profile_template = (
        Path(config.local_brain_repo).expanduser().parent
        / "profiles"
        / "hermes"
        / profile_name
    )
    if not profile_template.exists():
        discovered = registry_path.parent.parent / "profiles" / "hermes" / profile_name
        if discovered.exists():
            profile_template = discovered
    if not profile_template.exists():
        raise HarnessError(
            f"Hermes profile template {profile_name!r} not found next to {registry_path}"
        )
    workspace_slug = _slug_path(workspace or Path.cwd())
    hermes_home = state_home() / "local_brain" / "hermes" / workspace_slug / profile_name
    hermes_home.mkdir(parents=True, exist_ok=True)
    resolved_workspace = (workspace or Path.cwd()).expanduser().resolve()
    _materialize_hermes_config(profile_template, hermes_home, resolved_workspace)
    soul = profile_template / "SOUL.md"
    if soul.exists():
        (hermes_home / "SOUL.md").write_text(
            soul.read_text(encoding="utf-8"), encoding="utf-8"
        )
    return str(hermes_home)


def _materialize_hermes_config(
    profile_template: Path, hermes_home: Path, workspace: Path
) -> None:
    config_path = profile_template / "config.yaml"
    config = _load_yaml_mapping(config_path)
    config.setdefault("terminal", {})["cwd"] = str(workspace)
    overlay_path = workspace / ".hermes" / "config.yaml"
    if overlay_path.exists():
        config = _merge_mappings(config, _load_yaml_mapping(overlay_path))
    (hermes_home / "config.yaml").write_text(
        yaml.safe_dump(config, sort_keys=False), encoding="utf-8"
    )


def _load_yaml_mapping(path: Path) -> dict:
    value = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(value, dict):
        raise HarnessError(f"Hermes config must be a mapping: {path}")
    return value


def _merge_mappings(base: dict, overlay: dict) -> dict:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_mappings(merged[key], value)
        else:
            merged[key] = value
    return merged


def _slug_path(path: Path) -> str:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        resolved = path.expanduser().absolute()
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", str(resolved).strip("/"))
    return slug or "workspace"
