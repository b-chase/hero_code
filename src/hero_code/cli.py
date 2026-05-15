from __future__ import annotations

import argparse
import curses
import os
import sys
from pathlib import Path
from dataclasses import replace

from .config import ConfigError, load_config
from .harness import (
    HarnessError,
    agent_command,
    parse_harness,
    resolve_local_target,
    shell_command_with_env,
)
from .models import Harness, MalformedSession, Session
from .state import NotFound, StateError, StateStore
from . import tmux


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser(argv)
    args = parser.parse_args(argv)
    store = StateStore()
    try:
        return dispatch(args, store)
    except (HarnessError, StateError, tmux.TmuxError, ConfigError, MalformedSession) as exc:
        print(f"hc: {exc}", file=sys.stderr)
        return 1


COMMANDS = {
    "ls",
    "cc",
    "join",
    "attach",
    "status",
    "cleanup",
    "cleanup-all",
    "rename",
    "save",
    "restore",
    "install",
    "tmux-install",
    "doctor",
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

        install_p = subparsers.add_parser("install", help="install hc into ~/.local/bin")
        install_p.set_defaults(handler=cmd_install)

        tmux_p = subparsers.add_parser("tmux-install", help="install tmux key bindings")
        tmux_p.set_defaults(handler=cmd_tmux_install)

        doctor_p = subparsers.add_parser("doctor", help="reserved diagnostic command")
        doctor_p.set_defaults(handler=cmd_doctor)
        return parser

    parser.add_argument("identifier", nargs="?", help="session name/number to join or create")
    parser.add_argument("--codex", action="store_true", help="use Codex")
    parser.add_argument("--claude", action="store_true", help="use Claude")
    parser.add_argument("--opencode", action="store_true", help="use opencode")
    parser.add_argument(
        "--local",
        action="store_true",
        help="use opencode against the local llama-server registered in local_brain",
    )
    parser.add_argument("--shell", action="store_true", help="track a regular shell instead of an agent")
    parser.add_argument(
        "--yolo",
        action="store_true",
        help=(
            "disable approval prompts and sandbox in the underlying harness "
            "(codex: --dangerously-bypass-approvals-and-sandbox; "
            "claude: --dangerously-skip-permissions). Only use in trusted "
            "directories. Combined with hc-mcp, a compromised peer agent "
            "can drive a --yolo agent to arbitrary RCE."
        ),
    )
    parser.add_argument("--prompt", help="initial prompt for a new agent")
    parser.add_argument("--resume", action="store_true", help="resume the harness's last session")
    parser.add_argument("-j", "--join", action="store_true", help="attach after creating")
    parser.add_argument("--doctor", action="store_true", help="run diagnostics")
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
        return join_session(existing)

    config = load_config()
    explicit_harness = parse_harness(
        args.codex, args.claude, args.opencode, args.shell, args.local
    )
    harness = explicit_harness or config.default_harness
    local_model: str | None = None
    local_agent: str | None = None
    if args.local:
        local_model, local_agent = resolve_local_target(config)
        print(f"→ local: model={local_model} agent={local_agent or 'default'}")
    session = create_agent(
        store=store,
        name=args.identifier,
        harness=harness,
        prompt=args.prompt,
        yolo=args.yolo,
        resume=args.resume,
        directory=Path.cwd(),
        local_model=local_model,
        local_agent=local_agent,
    )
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
    local_model: str | None = None,
    local_agent: str | None = None,
) -> Session:
    session = store.create(name, harness, directory, local_model, local_agent)
    try:
        cmd = shell_command_with_env(
            session,
            agent_command(session, prompt=prompt, yolo=yolo, resume=resume),
        )
        tmux.create_session(session, cmd)
    except Exception:
        store.delete(session.number)
        raise
    return session


def launch_existing_session(
    store: StateStore,
    session: Session,
    prompt: str | None = None,
    yolo: bool = False,
    resume: bool = False,
) -> Session:
    session = replace(
        session,
        tmux_session=f"hc_{session.number}_{session.name}",
    )
    store.upsert(session)
    try:
        cmd = shell_command_with_env(
            session,
            agent_command(session, prompt=prompt, yolo=yolo, resume=resume),
        )
        tmux.create_session(session, cmd)
    except Exception:
        store.delete(session.number)
        raise
    return session


def cmd_join(args: argparse.Namespace, store: StateStore) -> int:
    prune_missing_sessions(store)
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
    if not sessions:
        if maybe_prompt_restore(store):
            sessions = sorted(store.all(), key=lambda s: s.number)
            if sessions:
                return print_sessions(sessions)
        print("No Hero Code sessions.")
        return 0
    return print_sessions(sessions)


def print_sessions(sessions: list[Session]) -> int:
    rows = []
    for session in sessions:
        rows.append(
            [
                str(session.number),
                session.name,
                session.harness,
                tmux.status(session).label,
                session.directory,
                session.status,
            ]
        )
    print_table(["#", "name", "harness", "state", "directory", "focus"], rows)
    return 0


def cmd_status(args: argparse.Namespace, store: StateStore) -> int:
    text = " ".join(args.text).strip()
    if not text:
        raise StateError("status text is required")
    session = store.update_status(args.identifier, text)
    print(f"Updated {session.number}/{session.name}: {session.status}")
    return 0


def cmd_cleanup(args: argparse.Namespace, store: StateStore) -> int:
    session = store.delete(args.identifier)
    tmux.kill(session)
    print(f"Cleaned up {session.number}/{session.name}")
    return 0


def cmd_cleanup_all(args: argparse.Namespace, store: StateStore) -> int:
    prune_missing_sessions(store)
    sessions = store.all()
    if not sessions:
        print("No Hero Code sessions.")
        return 0
    if not args.force:
        names = ", ".join(f"{s.number}/{s.name}" for s in sessions)
        answer = input(f"Clean up all Hero Code sessions ({names})? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Aborted.")
            return 1
    sessions = store.clear()
    for session in sessions:
        tmux.kill(session)
    print(f"Cleaned up {len(sessions)} session(s).")
    return 0


def cmd_rename(args: argparse.Namespace, store: StateStore) -> int:
    old_session, new_session = store.rename(args.identifier, args.new_name)
    tmux.rename(old_session, new_session)
    print(f"Renamed {old_session.number}/{old_session.name} to {new_session.number}/{new_session.name}")
    return 0


def cmd_save(args: argparse.Namespace, store: StateStore) -> int:
    prune_missing_sessions(store)
    path = store.save_snapshot(args.name)
    print(f"Saved {len(store.all())} session(s) to {path}")
    return 0


def cmd_restore(args: argparse.Namespace, store: StateStore) -> int:
    restored = restore_sessions_from_snapshot(store, args.name)
    if args.join and restored:
        return join_session(restored[0])
    return 0


def restore_sessions_from_snapshot(store: StateStore, name: str = "last") -> list[Session]:
    sessions = store.load_snapshot(name)
    restored = []
    skipped = []
    for session in sessions:
        existing = store.get_optional(session.number) or store.get_optional(session.name)
        if existing and tmux.has_session(existing.tmux_session):
            skipped.append(existing)
            continue
        if existing:
            store.delete(existing.number)
        restored.append(launch_existing_session(store, session))
    store.archive_snapshot(name)
    print(f"Restored {len(restored)} session(s) from snapshot {name!r}.")
    if skipped:
        print(f"Skipped {len(skipped)} already-running session(s).")
    return restored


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
    for command in ("hc", "hc-mcp"):
        source = scripts_dir / command
        source.write_text(
            "#!/bin/sh\n"
            f"exec uv run --project {sh_quote(project_root)} {command} \"$@\"\n"
        )
        source.chmod(0o755)
        target = bin_dir / command
        if target.exists() or target.is_symlink():
            target.unlink()
        target.symlink_to(source)
        installed.append((target, source))
    for target, source in installed:
        print(f"Installed {target} -> {source}")
    return 0


def cmd_tmux_install(args: argparse.Namespace, store: StateStore) -> int:
    snippet = tmux.install_tmux_config()
    for session in store.all():
        tmux.configure_session(session)
    print(f"Installed tmux bindings in {snippet}")
    print("Loaded tmux bindings into the running tmux server when available.")
    return 0


def cmd_doctor(args: argparse.Namespace, store: StateStore) -> int:
    print("hc doctor is reserved for the next diagnostic pass.")
    print(f"tracked sessions: {len(store.all())}")
    return 0


def cmd_cc(args: argparse.Namespace, store: StateStore) -> int:
    prune_missing_sessions(store)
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
                f"{tmux.status(session).label:<9} {session.directory} {session.status}"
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
        f"({session.harness}) in {session.directory}"
    )


def prune_missing_sessions(store: StateStore) -> list[Session]:
    return store.prune(lambda session: tmux.has_session(session.tmux_session))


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
