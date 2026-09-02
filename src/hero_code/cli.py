from __future__ import annotations

import argparse
import curses
import json
import os
import sys
import uuid
from pathlib import Path
from dataclasses import replace

from .config import (
    DEFAULT_MCP_HTTP_HOST,
    DEFAULT_MCP_HTTP_PORT,
    ConfigError,
    load_config,
)
from .harness import (
    HarnessError,
    DUAL_SOURCE_HARNESSES,
    LOCAL_COMPATIBLE_HARNESSES,
    agent_command,
    ensure_crush_local_brain_provider,
    hc_spawner_name,
    parse_harness,
    resolve_local_target,
    shell_command_with_env,
)
from .models import Harness, MalformedSession, Session
from .local_sync import load_runtime, sync_harnesses
from .state import (
    HOME_SESSION_NAME,
    HOME_SESSION_NUMBER,
    NotFound,
    StateError,
    StateStore,
    session_focus_preview,
    next_available_number,
)
from . import (
    cmd_convo,
    cmd_hooks,
    cmd_identity,
    cmd_team,
    daemon,
    doctor,
    identity,
    mcp_token,
    resume as session_resume,
    tmux,
)
from .team_store import TeamError


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser(argv)
    args = parser.parse_args(argv)
    store = StateStore()
    try:
        return dispatch(args, store)
    except (
        HarnessError,
        StateError,
        tmux.TmuxError,
        ConfigError,
        MalformedSession,
        identity.IdentityError,
        cmd_hooks.HookConfigError,
        TeamError,
    ) as exc:
        print(f"hc: {exc}", file=sys.stderr)
        return 1


COMMANDS = {
    "ls",
    "cc",
    "join",
    "attach",
    "peek",
    "status",
    "cleanup",
    "cleanup-all",
    "rename",
    "save",
    "restore",
    "history",
    "home",
    "install",
    "local-sync",
    "tmux-install",
    "doctor",
    "daemon",
    "mcp-server",
    "convo",
    "hooks",
    "identity",
    "team",
}


def build_parser(argv: list[str] | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hc")
    argv = argv or []
    if argv and argv[0] in COMMANDS:
        subparsers = parser.add_subparsers(dest="command", required=True)

        list_p = subparsers.add_parser("ls", help="list Hero Code sessions")
        list_p.set_defaults(handler=cmd_ls)

        cc_p = subparsers.add_parser("cc", help="open command center")
        cc_p.set_defaults(handler=cmd_cc)

        join_p = subparsers.add_parser("join", help="join a session by name or number")
        join_p.add_argument("identifier")
        join_p.set_defaults(handler=cmd_join)

        attach_p = subparsers.add_parser("attach", help="alias for join")
        attach_p.add_argument("identifier")
        attach_p.set_defaults(handler=cmd_join)

        peek_p = subparsers.add_parser("peek", help="show the tail of a session's pane without attaching")
        peek_p.add_argument("identifier")
        peek_p.add_argument("-n", "--lines", type=int, default=30)
        peek_p.set_defaults(handler=cmd_peek)

        status_p = subparsers.add_parser("status", help="update a session focus blurb")
        status_p.add_argument("identifier")
        status_p.add_argument("text", nargs=argparse.REMAINDER)
        status_p.set_defaults(handler=cmd_status)

        cleanup_p = subparsers.add_parser("cleanup", help="kill a session and remove state")
        cleanup_p.add_argument("identifier")
        cleanup_p.set_defaults(handler=cmd_cleanup)

        cleanup_all_p = subparsers.add_parser("cleanup-all", help="kill all sessions and remove state")
        cleanup_all_p.add_argument("-f", "--force", action="store_true")
        cleanup_all_p.set_defaults(handler=cmd_cleanup_all)

        rename_p = subparsers.add_parser("rename", help="rename a session")
        rename_p.add_argument("identifier")
        rename_p.add_argument("new_name")
        rename_p.set_defaults(handler=cmd_rename)

        save_p = subparsers.add_parser("save", help="save a restart snapshot")
        save_p.add_argument("name", nargs="?", default="last")
        save_p.set_defaults(handler=cmd_save)

        restore_p = subparsers.add_parser("restore", help="restore sessions from a snapshot")
        restore_p.add_argument("name", nargs="?", default="last")
        restore_p.add_argument("-j", "--join", action="store_true", help="join the first restored session")
        restore_p.set_defaults(handler=cmd_restore)

        history_p = subparsers.add_parser(
            "history", help="show agents previously active in a workspace"
        )
        history_p.add_argument(
            "directory", nargs="?", default=None,
            help="workspace directory (default: current directory)",
        )
        history_p.set_defaults(handler=cmd_history)

        home_p = subparsers.add_parser(
            "home", help="ensure the persistent #1 home shell exists"
        )
        home_p.set_defaults(handler=cmd_home)

        install_p = subparsers.add_parser("install", help="install hc into ~/.local/bin")
        install_p.set_defaults(handler=cmd_install)

        local_sync_p = subparsers.add_parser(
            "local-sync",
            help="publish the active local_brain model to supported harness catalogs",
        )
        local_sync_p.add_argument(
            "--runtime",
            type=Path,
            default=None,
            help="runtime metadata path (default: XDG local_brain/runtime.json)",
        )
        local_sync_p.add_argument("--json", action="store_true", help="emit JSON")
        local_sync_p.set_defaults(handler=cmd_local_sync)

        tmux_p = subparsers.add_parser("tmux-install", help="install tmux key bindings")
        tmux_p.set_defaults(handler=cmd_tmux_install)

        doctor_p = subparsers.add_parser("doctor", help="reserved diagnostic command")
        doctor_p.set_defaults(handler=cmd_doctor)

        daemon_p = subparsers.add_parser("daemon", help="manage the hc background daemon (hcd)")
        daemon_sub = daemon_p.add_subparsers(dest="daemon_cmd", required=True)
        daemon_sub.add_parser("start", help="fork hcd into the background")
        daemon_sub.add_parser("stop", help="terminate the running hcd")
        daemon_sub.add_parser("status", help="show whether hcd is running")
        daemon_sub.add_parser("foreground", help="run hcd attached (for debugging)")
        daemon_p.set_defaults(handler=cmd_convo.cmd_daemon)

        mcp_p = subparsers.add_parser(
            "mcp-server",
            help="manage the shared hc-mcp streamable-HTTP listener (opt-in)",
        )
        mcp_p.add_argument("--host", default=DEFAULT_MCP_HTTP_HOST)
        mcp_p.add_argument("--port", type=int, default=DEFAULT_MCP_HTTP_PORT)
        mcp_sub = mcp_p.add_subparsers(dest="mcp_server_cmd", required=True)
        mcp_sub.add_parser("start", help="fork the HTTP listener into the background")
        mcp_sub.add_parser("stop", help="terminate the running HTTP listener")
        mcp_sub.add_parser("status", help="show whether the HTTP listener is running")
        mcp_p.set_defaults(handler=cmd_mcp_server)

        convo_p = subparsers.add_parser("convo", help="manage async agent-to-agent conversations")
        convo_sub = convo_p.add_subparsers(dest="convo_cmd", required=True)
        convo_sub.add_parser("ls", help="list every conversation")
        cs = convo_sub.add_parser("show", help="print a conversation's transcript and exit")
        cs.add_argument("peer_a")
        cs.add_argument("peer_b", nargs="?")
        cw = convo_sub.add_parser("watch", help="stream a conversation's transcript live")
        cw.add_argument("peer_a")
        cw.add_argument("peer_b", nargs="?")
        ce = convo_sub.add_parser(
            "extend", help="compatibility alias: optionally refresh a semantic checkpoint"
        )
        ce.add_argument("peer_a")
        ce.add_argument("peer_b")
        ce.add_argument("--rounds", type=int, default=10)
        ce_summary = ce.add_mutually_exclusive_group()
        ce_summary.add_argument("--summary", help="cumulative semantic checkpoint")
        ce_summary.add_argument("--summary-file", type=Path, help="read checkpoint summary from a file")
        ce.add_argument(
            "--open-thread",
            action="append",
            default=[],
            help="open question or next step (repeat up to six times)",
        )
        compact = convo_sub.add_parser(
            "compact", help="replace the semantic checkpoint"
        )
        compact.add_argument("peer_a")
        compact.add_argument("peer_b")
        compact_summary = compact.add_mutually_exclusive_group(required=True)
        compact_summary.add_argument("--summary", help="cumulative semantic checkpoint")
        compact_summary.add_argument("--summary-file", type=Path, help="read checkpoint summary from a file")
        compact.add_argument(
            "--open-thread",
            action="append",
            default=[],
            help="open question or next step (repeat up to six times)",
        )
        cc = convo_sub.add_parser("cleanup", help="delete a specific conversation immediately")
        cc.add_argument("peer_a", help="agent name or 'a--b' pair id")
        cc.add_argument("peer_b", nargs="?")
        cp = convo_sub.add_parser(
            "prune", help="deprecated: frozen conversation budgets no longer exist"
        )
        cp.add_argument("--older-than-days", dest="older_than_days", type=int, default=30)
        convo_p.set_defaults(handler=cmd_convo.cmd_convo)

        hooks_p = subparsers.add_parser(
            "hooks", help="manage Claude/Codex/Antigravity lifecycle hook integration"
        )
        hooks_sub = hooks_p.add_subparsers(dest="hooks_cmd", required=True)
        for verb, help_text in (
            ("install", "install HC-owned lifecycle hooks for this project"),
            ("uninstall", "remove only HC-owned lifecycle hooks"),
            ("status", "show Claude, Codex, and Antigravity hook status"),
        ):
            h = hooks_sub.add_parser(verb, help=help_text)
            h.add_argument("--dir", dest="directory", default=None,
                           help="target project directory (default: cwd)")
        hooks_p.set_defaults(handler=cmd_hooks.cmd_hooks)

        identity_p = subparsers.add_parser(
            "identity", help="inspect or clear durable agent continuity memory"
        )
        identity_sub = identity_p.add_subparsers(dest="identity_cmd", required=True)
        identity_show = identity_sub.add_parser("show", help="show profile and current capsule")
        identity_show.add_argument("name")
        identity_history = identity_sub.add_parser("history", help="show retained raw compact snapshots")
        identity_history.add_argument("name")
        identity_clear = identity_sub.add_parser("clear", help="clear an explicit memory category")
        identity_clear.add_argument("name")
        identity_clear.add_argument(
            "part", choices=("profile", "capsule", "snapshots", "all")
        )
        identity_p.set_defaults(handler=cmd_identity.cmd_identity)
        cmd_team.add_parser(subparsers)
        return parser

    parser.formatter_class = argparse.RawDescriptionHelpFormatter
    parser.description = (
        "Tmux-backed harness for named coding-agent sessions.\n"
        "\n"
        "Bare invocation: `hc <name>` joins an existing session or creates a new\n"
        "one using the configured default harness. Use the flags below to pick a\n"
        "harness or pass an initial prompt."
    )
    parser.epilog = (
        "Subcommands (run `hc <subcommand> --help` for details):\n"
        "\n"
        "  ls               list Hero Code sessions\n"
        "  cc               open the command center (curses picker)\n"
        "  join <id>        join an existing session by name or number\n"
        "  attach <id>      alias for join\n"
        "  peek <id>        show the tail of a session's pane without attaching\n"
        "  status <id> ...  update a session's focus blurb\n"
        "  rename <id> <new>  rename a session\n"
        "  cleanup <id>     kill a session and remove its state\n"
        "  cleanup-all      kill every session (use -f to skip the confirm)\n"
        "  home             ensure the persistent #1 home shell\n"
        "  save [name]      snapshot all live sessions (default name: 'last')\n"
        "  restore [name]   relaunch sessions from a snapshot (default: 'last')\n"
        "  history [dir]    show agents previously active in a workspace\n"
        "  local-sync       wire the active local_brain model into harness catalogs\n"
        "  daemon ...       manage the hc background daemon (hcd)\n"
        "  team ...         durable project coordination pilot\n"
        "  convo ...        manage async agent-to-agent conversations\n"
        "  hooks ...        manage Claude Code, Codex, and Antigravity hook integration\n"
        "  identity ...     inspect or clear durable agent memory\n"
        "  install          install hc into ~/.local/bin\n"
        "  tmux-install     install hc's tmux key bindings\n"
        "  doctor           run diagnostics\n"
    )
    parser.add_argument("identifier", nargs="?", help="session name/number to join or create")
    parser.add_argument("--codex", action="store_true", help="use Codex")
    parser.add_argument("--claude", action="store_true", help="use Claude")
    parser.add_argument(
        "--antigravity", action="store_true", help="use Antigravity CLI"
    )
    parser.add_argument(
        "--gemini", dest="antigravity", action="store_true",
        help="compatibility alias for --antigravity",
    )
    parser.add_argument("--opencode", action="store_true", help="use opencode")
    parser.add_argument("--hermes", action="store_true", help="use Hermes Agent")
    parser.add_argument(
        "--prime",
        dest="prime_agent",
        action="store_true",
        help="use Prime Agent (prime-agent)",
    )
    parser.add_argument("--crush", action="store_true", help="use Crush")
    parser.add_argument(
        "--harness",
        choices=(
            "codex",
            "claude",
            "gemini",
            "antigravity",
            "opencode",
            "hermes",
            "pi",
            "local_agent",
            "prime_agent",
            "crush",
            "shell",
        ),
        help="select the harness directly",
    )
    parser.add_argument(
        "--local",
        "--devlocal",
        dest="local",
        action="store_true",
        help="use the local llama-server registered in local_brain",
    )
    parser.add_argument(
        "--helper-local",
        "--local-helper",
        dest="helper_local",
        action="store_true",
        help="use the configured CPU/RAM local helper profile",
    )
    parser.add_argument("--shell", action="store_true", help="track a regular shell instead of an agent")
    parser.add_argument(
        "--yolo",
        action="store_true",
        help=(
            "disable approval prompts and sandbox in the underlying harness "
            "(codex: --dangerously-bypass-approvals-and-sandbox; "
            "claude/antigravity: --dangerously-skip-permissions). Only use in trusted "
            "directories. Combined with hc-mcp, a compromised peer agent "
            "can drive a --yolo agent to arbitrary RCE."
        ),
    )
    parser.add_argument("--prompt", help="initial prompt for a new agent")
    parser.add_argument(
        "--provider",
        help="hosted provider for OpenCode (for example openrouter or moonshotai)",
    )
    parser.add_argument(
        "--model",
        help="hosted model for OpenCode; accepts provider/model or use with --provider",
    )
    parser.add_argument("--resume", action="store_true", help="resume the harness's last session")
    parser.add_argument(
        "--resume-id",
        help=(
            "resume this exact Codex, Claude, Antigravity, OpenCode, or Pi conversation ID; "
            "requires --resume and permits an intentional cross-project move"
        ),
    )
    parser.add_argument(
        "--family",
        action="store_true",
        help="opt into family lineage metadata for this session",
    )
    parser.add_argument(
        "--ephemeral",
        action="store_true",
        help="mark a family session as job-scoped instead of resident",
    )
    parser.add_argument("-j", "--join", action="store_true", help="attach after creating")
    parser.add_argument("--doctor", action="store_true", help="run diagnostics")
    parser.add_argument(
        "--monk-plan",
        dest="monk_plan",
        default=None,
        help=argparse.SUPPRESS,  # internal flag set by `monk` when wrapping hc
    )
    return parser


def dispatch(args: argparse.Namespace, store: StateStore) -> int:
    if getattr(args, "command", None):
        return args.handler(args, store)
    if args.doctor:
        return cmd_doctor(args, store)
    if not args.identifier:
        return cmd_ls(args, store)
    return cmd_start_or_join(args, store)


def cmd_start_or_join(args: argparse.Namespace, store: StateStore) -> int:
    prune_missing_sessions(store)
    existing = store.get_optional(args.identifier)
    if existing:
        ensure_home_session(store)
        return join_session(existing)

    if args.monk_plan:
        if (
            args.codex
            or args.claude
            or args.antigravity
            or args.opencode
            or args.hermes
            or args.prime_agent
            or args.crush
            or args.shell
            or args.local
            or args.helper_local
        ):
            raise HarnessError(
                "--monk-plan cannot be combined with explicit harness flags"
            )
        plan = _load_monk_plan(args.monk_plan)
        session = create_session_from_plan(store=store, name=args.identifier, plan=plan)
        ensure_home_session(store)
        print_created(session)
        if args.join:
            return join_session(session)
        return 0

    config = load_config()
    explicit_harness = parse_harness(
        args.codex,
        args.claude,
        args.opencode,
        args.shell,
        args.harness,
        antigravity=args.antigravity,
        hermes=args.hermes,
        prime_agent=args.prime_agent,
        crush=args.crush,
    )
    harness = explicit_harness or config.default_harness
    local_model: str | None = None
    local_agent: str | None = None
    provider: str | None = None
    model: str | None = None
    if args.helper_local:
        if (
            args.local
            or args.codex
            or args.claude
            or args.antigravity
            or args.opencode
            or args.hermes
            or args.prime_agent
            or args.crush
            or args.shell
        ):
            raise HarnessError(
                "--helper-local cannot be combined with other harness flags"
            )
        harness, local_model, local_agent = resolve_local_target(
            config,
            requested_alias=config.local_helper_alias,
            workspace=Path.cwd(),
            harness_override=explicit_harness,
        )
        if explicit_harness and explicit_harness not in LOCAL_COMPATIBLE_HARNESSES:
            raise HarnessError(
                f"--helper-local cannot be combined with --harness {explicit_harness}"
            )
        if explicit_harness:
            harness = explicit_harness
        print(
            f"→ helper-local: harness={harness} model={local_model} "
            f"agent={local_agent or 'default'}"
        )
    if args.local:
        local_harness, local_model, local_agent = resolve_local_target(
            config,
            workspace=Path.cwd(),
            harness_override=explicit_harness,
        )
        if explicit_harness and explicit_harness not in LOCAL_COMPATIBLE_HARNESSES:
            raise HarnessError(
                f"--local cannot be combined with --harness {explicit_harness}"
            )
        if explicit_harness:
            local_harness = explicit_harness
        harness = local_harness
        print(
            f"→ local: harness={local_harness} model={local_model} "
            f"agent={local_agent or 'default'}"
        )
    if (
        not args.local
        and not args.helper_local
        and explicit_harness in LOCAL_COMPATIBLE_HARNESSES
        and explicit_harness not in DUAL_SOURCE_HARNESSES
    ):
        harness, local_model, local_agent = resolve_local_target(
            config,
            requested_alias=config.local_helper_alias,
            workspace=Path.cwd(),
        )
        harness = explicit_harness
    if args.provider or args.model:
        if harness not in {"opencode", "prime_agent"}:
            raise HarnessError(
                "--provider/--model are currently supported only by OpenCode "
                "and Prime Agent"
            )
        if harness == "opencode":
            provider, model = _normalize_opencode_model(args.provider, args.model)
        else:
            provider, model = _normalize_prime_agent_model(args.provider, args.model)
    if harness == "crush":
        ensure_crush_local_brain_provider(config)
    if args.ephemeral and not args.family:
        raise StateError("--ephemeral requires --family")
    session = create_agent(
        store=store,
        name=args.identifier,
        harness=harness,
        prompt=args.prompt,
        yolo=args.yolo,
        resume=args.resume,
        resume_id=args.resume_id,
        directory=Path.cwd(),
        local_model=local_model,
        local_agent=local_agent,
        provider=provider,
        model=model,
        family=args.family,
        ephemeral=args.ephemeral,
    )
    ensure_home_session(store)
    print_created(session)
    if args.join:
        return join_session(session)
    return 0


def create_agent(
    store: StateStore,
    name: str,
    harness: Harness,
    prompt: str | None,
    yolo: bool,
    resume: bool,
    directory: Path,
    resume_id: str | None = None,
    local_model: str | None = None,
    local_agent: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    family: bool = False,
    ephemeral: bool = False,
) -> Session:
    if resume_id:
        if not resume:
            raise HarnessError("--resume-id requires --resume")
        if harness not in {"codex", "claude", "antigravity", "opencode", "pi"}:
            raise HarnessError(
                "--resume-id is only supported for Codex, Claude, Antigravity, OpenCode, and Pi sessions"
            )
        if harness == "opencode":
            if not resume_id.startswith("ses_"):
                raise HarnessError("OpenCode --resume-id must start with ses_")
        else:
            try:
                uuid.UUID(resume_id)
            except ValueError as exc:
                raise HarnessError("--resume-id must be a UUID") from exc
    parent_session = hc_spawner_name() if family else None
    session = store.create(
        name,
        harness,
        directory,
        local_model,
        local_agent,
        provider=provider,
        model=model,
        parent_session=parent_session,
        family=family,
        ephemeral=ephemeral,
        yolo=yolo,
    )
    team_env: dict[str, str] = {}
    try:
        if resume_id:
            session = replace(session, resume_id=resume_id)
            store.upsert(session)
        elif resume:
            if harness in {"codex", "opencode"}:
                resume_id = session_resume.select_inactive_resume_id(session, store.all())
                if not resume_id:
                    raise HarnessError(
                        f"no inactive {harness.title()} conversation found for this workspace; "
                        "refusing to resume an already-running agent"
                    )
                if harness == "opencode":
                    prior = next(
                        (
                            item
                            for item in session_resume.opencode_conversations()
                            if item.session_id == resume_id
                        ),
                        None,
                    )
                    session = replace(
                        session,
                        resume_id=resume_id,
                        provider=provider or (prior.provider if prior else None),
                        model=model or (prior.model if prior else None),
                    )
                else:
                    session = replace(session, resume_id=resume_id)
                store.upsert(session)
            elif harness in {"claude", "antigravity"}:
                # StateStore assigns UUIDs to Claude. Antigravity allocates
                # its own IDs, so both harnesses discover a matching prior
                # named conversation before launching an exact resume.
                # Discover the existing named/cwd-matched conversation first.
                candidate = replace(session, resume_id="")
                resume_id = (
                    session_resume.select_inactive_resume_id(candidate, store.all())
                    if harness == "antigravity"
                    else session_resume.exact_resume_id(candidate)
                )
                if not resume_id:
                    raise HarnessError(
                        f"no prior {harness.title()} conversation found for this named "
                        "workspace session"
                    )
                session = replace(session, resume_id=resume_id)
                store.upsert(session)
        _ensure_daemon()
        try:
            team_env = cmd_team.provision_session(session)
        except TeamError as exc:
            print(
                f"hc: HC Team identity unavailable for {session.name} ({exc}); "
                "the session will start, but team tools will fail loudly",
                file=sys.stderr,
            )
        cmd = shell_command_with_env(
            session,
            agent_command(
                _prepare_session_launch(session),
                prompt=prompt,
                yolo=yolo,
                resume=resume,
                extra_env=team_env,
            ),
            # The bearer goes into the pane environment only, never into
            # `agent_command`'s extra_env — that feeds the prime-agent
            # identity extension, which must not carry a credential.
            extra_env=team_env,
        )
        tmux.create_session(session, cmd)
    except Exception:
        if team_env:
            cmd_team.retire_session(session)
        mcp_token.revoke(session.number)
        store.delete(session.number)
        raise
    store.record_history(session, "started")
    return session


def _normalize_prime_agent_model(
    provider: str | None, model: str | None
) -> tuple[str | None, str | None]:
    """Normalize Prime Agent's provider/model selector without silent fallback.

    prime-agent takes ``--provider`` and ``--model`` as separate flags and also
    accepts a bare ``--model provider/model``. The harness is independent of the
    model: a prime_agent session can be driven by anthropic, openrouter,
    moonshotai, minimax, or the local llama-server via the ``local_brain``
    provider, and the operator can still switch models inside the session.
    """
    if not model:
        raise HarnessError("--provider requires --model")
    provider = provider.strip() if provider else None
    model = model.strip()
    if not model or (provider is not None and not provider):
        raise HarnessError("Prime Agent provider and model must not be blank")
    if provider:
        prefix, separator, remainder = model.partition("/")
        if separator and prefix == provider:
            model = remainder
        return provider, model
    if "/" in model:
        parsed_provider, parsed_model = model.split("/", 1)
        return parsed_provider, parsed_model
    # A bare model name is legal for prime-agent: it resolves against the
    # configured default provider rather than failing.
    return None, model


def _normalize_opencode_model(
    provider: str | None, model: str | None
) -> tuple[str | None, str | None]:
    """Normalize OpenCode's provider/model selector without silent fallback."""
    if not model:
        raise HarnessError("--provider requires --model")
    provider = provider.strip() if provider else None
    model = model.strip()
    if not model or (provider is not None and not provider):
        raise HarnessError("OpenCode provider and model must not be blank")
    if provider:
        prefix, separator, remainder = model.partition("/")
        if separator and prefix == provider:
            model = remainder
        elif separator and prefix in {
            "openrouter", "opencode", "moonshotai", "anthropic", "openai", "google"
        }:
            raise HarnessError(
                f"OpenCode model selects provider {prefix!r}, conflicting with --provider {provider!r}"
            )
        return provider, model
    if "/" not in model:
        raise HarnessError(
            "OpenCode --model must be provider/model when --provider is omitted"
        )
    parsed_provider, parsed_model = model.split("/", 1)
    return parsed_provider, parsed_model


def _load_monk_plan(path: str) -> dict:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessError(f"cannot read monk plan {path}: {exc}") from exc
    for key in ("argv", "env", "cwd", "harness"):
        if key not in data:
            raise HarnessError(f"monk plan {path} missing {key!r}")
    return data


def create_session_from_plan(
    *,
    store: StateStore,
    name: str,
    plan: dict,
) -> Session:
    harness: Harness = plan["harness"]
    cwd = Path(plan["cwd"])
    parent_session = hc_spawner_name()
    session = store.create(name, harness, cwd, parent_session=parent_session, family=True)
    try:
        cmd = shell_command_with_env(
            session, plan["argv"], extra_env=plan["env"]
        )
        tmux.create_session(session, cmd)
    except Exception:
        mcp_token.revoke(session.number)
        store.delete(session.number)
        raise
    _ensure_daemon()
    store.record_history(session, "started")
    return session


def _ensure_daemon() -> None:
    """Make sure hcd is running. Non-fatal — session creation still succeeds
    even if the daemon won't start; the user just won't get live notifications.
    """
    # A forked daemon inherits pytest's executable/process title and outlives
    # the temporary HC_STATE_HOME, producing the sleeping pytest-shaped
    # orphans that previously held gigabytes of swap. Daemon lifecycle has
    # dedicated tests; ordinary session-construction tests must never fork it.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    try:
        daemon.ensure_running()
    except Exception as exc:
        print(
            f"hc: could not start hcd ({exc}); convos will still work but "
            "live notifications won't fire until you run `hc daemon start`",
            file=sys.stderr,
        )


def cmd_mcp_server(args: argparse.Namespace, store: StateStore) -> int:
    """Manage the shared hc-mcp streamable-HTTP listener.

    Opt-in and unused by default: every harness still reaches hc-mcp over
    stdio. This exists so the transport can be run and exercised before any
    client is pointed at it.
    """
    from . import mcp_http

    sub = args.mcp_server_cmd
    if sub == "start":
        try:
            pid = mcp_http.start(args.host, args.port)
        except mcp_http.McpHttpError as exc:
            print(f"hc mcp-server: {exc}", file=sys.stderr)
            return 1
        print(
            f"hc-mcp http listening on http://{args.host}:{args.port}/mcp "
            f"(pid {pid}); log at {mcp_http.mcp_http_logfile()}"
        )
        return 0
    if sub == "stop":
        stopped = mcp_http.stop()
        print("hc-mcp http stopped" if stopped else "hc-mcp http not running")
        return 0 if stopped else 1
    if sub == "status":
        pid = mcp_http.is_running()
        print(
            f"hc-mcp http running (pid {pid})" if pid else "hc-mcp http not running"
        )
        print(f"  pidfile: {mcp_http.mcp_http_pidfile()}")
        print(f"  logfile: {mcp_http.mcp_http_logfile()}")
        return 0 if pid else 1
    # No `token` subcommand. The registry stores hashes, so a live token
    # cannot be read back, and adding a plaintext copy on disk would trade the
    # design's main property for operator convenience.
    raise StateError(f"unknown mcp-server subcommand: {sub}")


def _prepare_session_launch(session: Session) -> Session:
    """Provision harness integrations that must exist before process startup."""
    if session.harness == "antigravity":
        try:
            cmd_hooks.ensure_antigravity_workspace(Path(session.directory))
        except cmd_hooks.HookConfigError as exc:
            raise HarnessError(f"cannot prepare Antigravity workspace: {exc}") from exc
    return session


def launch_existing_session(
    store: StateStore,
    session: Session,
    prompt: str | None = None,
    yolo: bool | None = None,
    resume: bool = False,
) -> Session:
    session = replace(
        session,
        tmux_session=f"hc_{session.number}_{session.name}",
    )
    store.upsert(session)
    team_env: dict[str, str] = {}
    try:
        _ensure_daemon()
        try:
            team_env = cmd_team.provision_session(session)
        except TeamError as exc:
            print(
                f"hc: HC Team identity unavailable for {session.name} ({exc}); "
                "the session will start, but team tools will fail loudly",
                file=sys.stderr,
            )
        cmd = shell_command_with_env(
            session,
            agent_command(
                _prepare_session_launch(session),
                prompt=prompt,
                yolo=session.yolo if yolo is None else yolo,
                resume=resume,
                extra_env=team_env,
            ),
            extra_env=team_env,
        )
        tmux.create_session(session, cmd)
    except Exception:
        if team_env:
            cmd_team.retire_session(session)
        mcp_token.revoke(session.number)
        store.delete(session.number)
        raise
    store.record_history(session, "started")
    return session


def cmd_join(args: argparse.Namespace, store: StateStore) -> int:
    prune_missing_sessions(store)
    ensure_home_session(store)
    return join_session(store.resolve(args.identifier))


def join_session(session: Session) -> int:
    if not tmux.has_session(session.tmux_session):
        raise tmux.TmuxError(
            f"session {session.number}/{session.name} exists in state but tmux is missing it"
        )
    tmux.attach(session)
    return 0


def cmd_ls(args: argparse.Namespace, store: StateStore) -> int:
    prune_missing_sessions(store)
    sessions = sorted(store.all(), key=lambda s: s.number)
    non_home_sessions = [
        session for session in sessions if session.name != HOME_SESSION_NAME
    ]
    if not non_home_sessions:
        if maybe_prompt_restore(store):
            sessions = sorted(store.all(), key=lambda s: s.number)
            if any(session.name != HOME_SESSION_NAME for session in sessions):
                return print_sessions(sessions)
    ensure_home_session(store)
    sessions = sorted(store.all(), key=lambda s: s.number)
    return print_sessions(sessions)


def print_sessions(sessions: list[Session]) -> int:
    rows = []
    for session in sessions:
        rows.append(
            [
                str(session.number),
                session.name,
                session.harness,
                "ephemeral" if session.ephemeral else "resident",
                session.parent_session,
                session.family_id,
                tmux.status(session).label,
                session.directory,
                session_focus_preview(session),
            ]
        )
    print_table(
        ["#", "name", "harness", "class", "parent", "family", "state", "directory", "focus"],
        rows,
    )
    return 0


def cmd_peek(args: argparse.Namespace, store: StateStore) -> int:
    session = store.resolve(args.identifier)
    print(tmux.capture_pane(session, lines=args.lines))
    return 0


def cmd_status(args: argparse.Namespace, store: StateStore) -> int:
    text = " ".join(args.text).strip()
    if not text:
        raise StateError("status text is required")
    session = store.update_status(args.identifier, text)
    print(f"Updated {session.number}/{session.name}: {session.status}")
    return 0


def cmd_cleanup(args: argparse.Namespace, store: StateStore) -> int:
    session = store.resolve(args.identifier)
    if session.name == HOME_SESSION_NAME:
        raise StateError(
            "the persistent home shell is protected; it can only be rebuilt explicitly"
        )
    cmd_team.retire_session(session)
    mcp_token.revoke(session.number)
    session = store.delete(session.number)
    store.record_history(session, "stopped")
    tmux.kill(session)
    print(f"Cleaned up {session.number}/{session.name}")
    return 0


def cmd_cleanup_all(args: argparse.Namespace, store: StateStore) -> int:
    ensure_home_session(store)
    prune_missing_sessions(store)
    ensure_home_session(store)
    sessions = [
        session for session in store.all() if session.name != HOME_SESSION_NAME
    ]
    if not sessions:
        print("No Hero Code sessions.")
        return 0
    if not args.force:
        names = ", ".join(f"{s.number}/{s.name}" for s in sessions)
        answer = input(f"Clean up all Hero Code sessions ({names})? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Aborted.")
            return 1
    for session in sessions:
        cmd_team.retire_session(session)
        mcp_token.revoke(session.number)
        store.delete(session.number)
        store.record_history(session, "stopped")
    for session in sessions:
        tmux.kill(session)
    print(f"Cleaned up {len(sessions)} session(s).")
    return 0


def cmd_rename(args: argparse.Namespace, store: StateStore) -> int:
    target = store.resolve(args.identifier)
    if target.name == HOME_SESSION_NAME or args.new_name == HOME_SESSION_NAME:
        raise StateError("the reserved home session cannot be renamed")
    identity.ensure_rename_available(target.name, args.new_name)
    old_session, new_session = store.rename(args.identifier, args.new_name)
    try:
        identity.rename(old_session.name, new_session.name)
    except identity.IdentityError:
        # Keep session state and durable identity keyed together if the
        # filesystem move unexpectedly fails after the preflight check.
        store.rename(new_session.number, old_session.name)
        raise
    tmux.rename(old_session, new_session)
    print(f"Renamed {old_session.number}/{old_session.name} to {new_session.number}/{new_session.name}")
    return 0


def cmd_save(args: argparse.Namespace, store: StateStore) -> int:
    ensure_home_session(store)
    prune_missing_sessions(store)
    ensure_home_session(store)
    sessions = session_resume.bind_resume_ids(store.all())
    for session in sessions:
        store.upsert(session)
    path = store.save_snapshot(args.name)
    print(f"Saved {len(store.all())} session(s) to {path}")
    unbound = [
        session
        for session in sessions
        if session.harness in {"codex", "claude", "antigravity", "opencode", "pi"} and not session.resume_id
    ]
    if unbound:
        names = ", ".join(f"{session.number}/{session.name}" for session in unbound)
        print(
            f"hc: warning: no resumable conversation identity found for {names}; "
            "restore would start those sessions fresh",
            file=sys.stderr,
        )
    return 0


def cmd_restore(args: argparse.Namespace, store: StateStore) -> int:
    restored = restore_sessions_from_snapshot(store, args.name)
    if args.join and restored:
        return join_session(restored[0])
    return 0


def cmd_history(args: argparse.Namespace, store: StateStore) -> int:
    """Show current and prior HC agents observed in one workspace."""
    directory = Path(args.directory).expanduser() if args.directory else Path.cwd()
    if not directory.is_dir():
        raise StateError(f"history directory is not a directory: {directory}")
    resolved = directory.resolve()
    history = store.history_for_directory(resolved)
    if not history:
        print(f"No HC agents recorded for {resolved}.")
        return 0
    print_table(
        ["name", "harness", "first seen", "last seen", "observations", "now"],
        [
            [
                item.name,
                item.harness,
                item.first_seen,
                item.last_seen,
                str(item.observations),
                "active" if item.active_now else "past",
            ]
            for item in history
        ],
    )
    return 0


def cmd_home(args: argparse.Namespace, store: StateStore) -> int:
    session = ensure_home_session(store)
    print(session.tmux_session)
    return 0


def _home_directory() -> Path:
    return Path(os.environ.get("AGENT_PROJECTS_ROOT", "~/projects")).expanduser().resolve()


def ensure_home_session(store: StateStore) -> Session:
    """Ensure #1/home exists, adopting mobile_agent's legacy tmux shell."""
    existing = store.get_optional(HOME_SESSION_NAME)
    if existing is not None:
        if existing.harness != "shell":
            raise StateError("home exists but is not the reserved #1 shell session")
        if existing.number != HOME_SESSION_NUMBER:
            if tmux.has_session(existing.tmux_session):
                raise StateError("home must be rebuilt before it can move to reserved #1")
            store.delete(existing.number)
            existing = None
        elif not tmux.has_session(existing.tmux_session):
            store.delete(existing.number)
            existing = None
        else:
            return existing

    occupant = store.get_optional(HOME_SESSION_NUMBER)
    if occupant is not None:
        if tmux.has_session(occupant.tmux_session):
            raise StateError(
                f"cannot create home: live session {occupant.number}/{occupant.name} "
                "still occupies #1"
            )
        store.delete(occupant.number)
        reassigned_number = next_available_number(store.all())
        store.upsert(
            replace(
                occupant,
                number=reassigned_number,
                tmux_session=f"hc_{reassigned_number}_{occupant.name}",
            )
        )

    directory = _home_directory()
    if not directory.is_dir():
        raise StateError(f"home shell directory does not exist: {directory}")
    session = store.create(HOME_SESSION_NAME, "shell", directory)
    try:
        if tmux.has_session(HOME_SESSION_NAME):
            tmux.rename_untracked(HOME_SESSION_NAME, session)
        elif not tmux.has_session(session.tmux_session):
            cmd = shell_command_with_env(session, agent_command(session))
            tmux.create_session(session, cmd)
    except Exception:
        store.delete(session.number)
        raise
    return session


def restore_sessions_from_snapshot(store: StateStore, name: str = "last") -> list[Session]:
    sessions = store.load_snapshot(name)
    home = ensure_home_session(store)
    if not tmux.has_session(home.tmux_session):
        # A state record without a tmux shell is not a usable home session.
        # Remove it now so the next restore/home command will rebuild it
        # instead of displaying a permanent-but-dead #1 placeholder.
        store.delete(home.number)
        raise tmux.TmuxError(
            f"home shell did not stay running: {home.tmux_session}"
        )
    restored = []
    adopted = []
    skipped = []
    failures = []
    for session in sessions:
        if session.name == HOME_SESSION_NAME:
            skipped.append(home)
            continue
        try:
            result, disposition = _restore_snapshot_session(store, session)
        except Exception as exc:
            failures.append((session.name, str(exc)))
            continue
        if disposition == "restored":
            restored.append(result)
        elif disposition == "adopted":
            adopted.append(result)
        else:
            skipped.append(result)

    if failures:
        failure_details = "; ".join(
            f"{session_name}: {reason}" for session_name, reason in failures
        )
        print(
            f"Restore incomplete: started {len(restored)}, adopted {len(adopted)}, "
            f"and skipped {len(skipped)} session(s). Snapshot {name!r} was retained.",
            file=sys.stderr,
        )
        raise StateError(f"restore incomplete ({failure_details})")

    store.archive_snapshot(name)
    print(f"Restored {len(restored)} session(s) from snapshot {name!r}.")
    if adopted:
        print(f"Adopted {len(adopted)} already-running tmux session(s).")
    if skipped:
        print(f"Skipped {len(skipped)} already-running session(s).")
    return restored


def _restore_snapshot_session(
    store: StateStore, session: Session
) -> tuple[Session, str]:
    """Restore one snapshot record without losing a live tmux session.

    A machine restart can leave tmux resurrected before HC's state file is
    available, or an earlier restore attempt can create tmux state and then
    lose its corresponding HC record.  An exact canonical tmux name is a
    reliable enough identity to adopt here: HC created that name from the
    snapshot's number and agent name.
    """
    existing = store.get_optional(session.name)
    if existing is not None:
        if tmux.has_session(existing.tmux_session):
            return existing, "skipped"
        store.delete(existing.number)

    orphan_tmux_session = session.tmux_session
    orphan_exists = tmux.has_session(orphan_tmux_session)
    number_occupant = store.get_optional(session.number)
    if session.number == HOME_SESSION_NUMBER or number_occupant is not None:
        number = next_available_number(store.all())
        session = replace(
            session,
            number=number,
            tmux_session=f"hc_{number}_{session.name}",
        )

    if orphan_exists:
        if session.tmux_session != orphan_tmux_session:
            # The snapshot's number is in use by another live HC record. Move
            # the orphan to the safe remapped number before adopting it.
            tmux.rename_untracked(orphan_tmux_session, session)
        else:
            tmux.configure_session(session)
        if not tmux.has_session(session.tmux_session):
            raise tmux.TmuxError(
                f"tmux session exited while adopting: {session.tmux_session}"
            )
        store.upsert(session)
        return session, "adopted"

    if tmux.has_session(session.tmux_session):
        tmux.configure_session(session)
        if not tmux.has_session(session.tmux_session):
            raise tmux.TmuxError(
                f"tmux session exited while adopting: {session.tmux_session}"
            )
        store.upsert(session)
        return session, "adopted"

    if not session.resume_id:
        session = replace(session, resume_id=session_resume.exact_resume_id(session))
    restored = launch_existing_session(store, session, resume=bool(session.resume_id))
    return restored, "restored"


def cmd_install(args: argparse.Namespace, store: StateStore) -> int:
    # Resolve the project root from this file's location, NOT from cwd.
    # Layout: <project_root>/src/hero_code/cli.py
    project_root = Path(__file__).resolve().parent.parent.parent
    if not (project_root / "pyproject.toml").is_file():
        raise SystemExit(
            f"cmd_install: expected pyproject.toml at {project_root}; "
            "hc install only works from an editable checkout of hero_code."
        )

    bin_dir = Path.home() / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    scripts_dir = project_root / "scripts"
    scripts_dir.mkdir(exist_ok=True)
    installed = []
    for command in (
        "hc",
        "hc-mcp",
        "hc-tool",
        "hc-hook-session-start",
        "hc-hook-project-wiki",
        "hc-hook-post-compact",
        "hc-hook-gemini-session-start",
        "hc-hook-gemini-pre-compress",
        "hc-hook-antigravity-pre-invocation",
        "hc-hook-opencode",
    ):
        source = scripts_dir / command
        entrypoint = project_root / ".venv" / "bin" / command
        if not entrypoint.is_file():
            raise SystemExit(
                f"cmd_install: missing {entrypoint}; run `uv sync` in {project_root} first."
            )
        source.write_text(_installed_launcher_script(entrypoint))
        source.chmod(0o755)
        target = bin_dir / command
        if target.exists() or target.is_symlink():
            target.unlink()
        target.symlink_to(source)
        installed.append((target, source))
    for target, source in installed:
        print(f"Installed {target} -> {source}")
    return 0


def cmd_local_sync(args: argparse.Namespace, store: StateStore) -> int:
    runtime = load_runtime(args.runtime)
    results = sync_harnesses(load_config(), runtime)
    if args.json:
        print(
            json.dumps(
                {
                    "runtime": runtime.as_dict(),
                    "harnesses": [
                        {
                            "harness": item.harness,
                            "path": str(item.path),
                            "changed": item.changed,
                            "detail": item.detail,
                        }
                        for item in results
                    ],
                },
                indent=2,
            )
        )
    else:
        for item in results:
            action = "updated" if item.changed else "ready"
            print(f"{item.harness}: {action} {item.detail} ({item.path})")
    return 0


def _installed_launcher_script(entrypoint: Path) -> str:
    """Build a launcher that works outside an interactive login-shell PATH."""
    return f'#!/bin/sh\nexec {sh_quote(entrypoint)} "$@"\n'


def cmd_tmux_install(args: argparse.Namespace, store: StateStore) -> int:
    snippet = tmux.install_tmux_config()
    for session in store.all():
        tmux.configure_session(session)
    print(f"Installed tmux bindings in {snippet}")
    print("Loaded tmux bindings into the running tmux server when available.")
    return 0


def cmd_doctor(args: argparse.Namespace, store: StateStore) -> int:
    results = doctor.run_checks(store)
    print(doctor.format_results(results))
    return 1 if any(r.status == doctor.FAIL for r in results) else 0
    print(f"tracked sessions: {len(store.all())}")
    return 0


def cmd_cc(args: argparse.Namespace, store: StateStore) -> int:
    prune_missing_sessions(store)
    ensure_home_session(store)
    return curses.wrapper(command_center, store)


def command_center(stdscr, store: StateStore) -> int:
    selected = 0
    pending = ""
    while True:
        prune_missing_sessions(store)
        sessions = sorted(store.all(), key=lambda s: s.number)
        selected = max(0, min(selected, len(sessions) - 1))
        stdscr.erase()
        header = "Hero Code Command Center  Enter=join  #=jump  s=cleanup  r=refresh  q=quit"
        if pending:
            header += f"  [#{pending}]"
        stdscr.addstr(0, 0, header)
        if not sessions:
            stdscr.addstr(2, 0, "No Hero Code sessions.")
        for idx, session in enumerate(sessions):
            marker = "> " if idx == selected else "  "
            line = (
                f"{marker}{session.number:<3} {session.name:<18} {session.harness:<8} "
                f"{tmux.status(session).label:<9} {session.directory} "
                f"{session_focus_preview(session)}"
            )
            attr = curses.A_REVERSE if idx == selected else curses.A_NORMAL
            stdscr.addnstr(idx + 2, 0, line, max(0, curses.COLS - 1), attr)
        key = stdscr.getch()
        if key in (ord("q"), 27):
            return 0
        if key == ord("r"):
            pending = ""
            continue
        if key in (curses.KEY_DOWN, ord("j")) and sessions:
            selected = min(selected + 1, len(sessions) - 1)
            pending = ""
        elif key in (curses.KEY_UP, ord("k")) and sessions:
            selected = max(selected - 1, 0)
            pending = ""
        elif key in (10, 13) and sessions:
            tmux.attach(sessions[selected])
            return 0
        elif key == ord("s") and sessions:
            session = store.delete(sessions[selected].number)
            tmux.kill(session)
            pending = ""
        elif 0x30 <= key <= 0x39 and sessions:
            pending += chr(key)
            match_idx = next(
                (i for i, s in enumerate(sessions) if str(s.number) == pending),
                None,
            )
            ambiguous = any(
                str(s.number).startswith(pending) and str(s.number) != pending
                for s in sessions
            )
            if match_idx is not None and not ambiguous:
                tmux.attach(sessions[match_idx])
                return 0
            if match_idx is not None:
                selected = match_idx
            elif not any(str(s.number).startswith(pending) for s in sessions):
                pending = ""
        else:
            pending = ""


def print_created(session: Session) -> None:
    print(
        f"Started {session.number}/{session.name} "
        f"({session.harness}, {'ephemeral' if session.ephemeral else 'resident'}) "
        f"in {session.directory}"
    )


def prune_missing_sessions(store: StateStore) -> list[Session]:
    # Do not keep a dead home record merely because #1 is reserved.  Keeping
    # it was what produced the misleading "home" entry with no actual pane
    # after reboot. Callers that expose or rely on the home shell immediately
    # follow this with ensure_home_session().
    removed = store.prune(lambda session: tmux.has_session(session.tmux_session))
    for session in removed:
        # A pane that vanished without `hc cleanup` is the usual way a session
        # ends. Revoke here too, or the registry accumulates keys for sessions
        # nobody explicitly tore down.
        mcp_token.revoke(session.number)
        store.record_history(session, "stopped")
    return removed


def maybe_prompt_restore(store: StateStore) -> bool:
    if not store.has_snapshot("last"):
        return False
    if not sys.stdin.isatty():
        return False
    answer = input("Saved Hero Code sessions found. Restore them now? [y/N] ")
    if answer.strip().lower() not in ("y", "yes"):
        return False
    restore_sessions_from_snapshot(store, "last")
    return True


def print_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [
        max(len(headers[idx]), *(len(row[idx]) for row in rows))
        for idx in range(len(headers))
    ]
    print("  ".join(header.ljust(widths[idx]) for idx, header in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(value.ljust(widths[idx]) for idx, value in enumerate(row)))


def sh_quote(path: Path) -> str:
    import shlex

    return shlex.quote(str(path))


if __name__ == "__main__":
    raise SystemExit(main())
