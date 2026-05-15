from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .models import Session


class TmuxError(RuntimeError):
    pass


@dataclass(frozen=True)
class TmuxStatus:
    exists: bool
    attached: bool = False
    windows: int = 0

    @property
    def label(self) -> str:
        if not self.exists:
            return "missing"
        return "attached" if self.attached else "running"


def run_tmux(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["tmux", *args],
        check=check,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def has_session(tmux_session: str) -> bool:
    result = run_tmux(["has-session", "-t", tmux_session], check=False)
    return result.returncode == 0


def status(session: Session) -> TmuxStatus:
    if not has_session(session.tmux_session):
        return TmuxStatus(exists=False)
    result = run_tmux(
        [
            "display-message",
            "-p",
            "-t",
            session.tmux_session,
            "#{session_attached} #{session_windows}",
        ]
    )
    attached_s, windows_s = result.stdout.strip().split(maxsplit=1)
    return TmuxStatus(
        exists=True,
        attached=attached_s != "0",
        windows=int(windows_s),
    )


def create_session(session: Session, command: str) -> None:
    if has_session(session.tmux_session):
        raise TmuxError(f"tmux session already exists: {session.tmux_session}")
    run_tmux(
        [
            "new-session",
            "-d",
            "-s",
            session.tmux_session,
            "-c",
            session.directory,
            command,
        ]
    )
    configure_session(session)


def configure_session(session: Session) -> None:
    if not has_session(session.tmux_session):
        return
    run_tmux(["set-option", "-t", session.tmux_session, "history-limit", "50000"])
    run_tmux(["set-option", "-t", session.tmux_session, "mouse", "on"])


def attach(session: Session) -> None:
    if os.environ.get("TMUX"):
        run_tmux(["switch-client", "-t", session.tmux_session])
        return
    os.execvp("tmux", ["tmux", "attach-session", "-t", session.tmux_session])


def kill(session: Session) -> None:
    run_tmux(["kill-session", "-t", session.tmux_session], check=False)


def rename(old_session: Session, new_session: Session) -> None:
    if has_session(old_session.tmux_session):
        run_tmux(["rename-session", "-t", old_session.tmux_session, new_session.tmux_session])


def send_text(session: Session, text: str, enter: bool = True) -> None:
    if not has_session(session.tmux_session):
        raise TmuxError(f"tmux session is not running: {session.tmux_session}")
    # `-l` forces literal interpretation so payloads like "C-c", "Enter", or
    # "q" reach the target pane as text rather than as named keys. `--` ends
    # tmux's own option parsing so a leading "-" in the payload isn't taken
    # as a flag.
    run_tmux(["send-keys", "-l", "-t", session.tmux_session, "--", text])
    if enter:
        run_tmux(["send-keys", "-t", session.tmux_session, "Enter"])


def split_shell_here() -> None:
    pane_path = run_tmux(["display-message", "-p", "#{pane_current_path}"]).stdout.strip()
    run_tmux(["split-window", "-c", pane_path])


def install_tmux_config() -> Path:
    snippet_dir = Path.home() / ".config" / "hero_code"
    snippet_dir.mkdir(parents=True, exist_ok=True)
    snippet = snippet_dir / "tmux.conf"
    snippet.write_text(
        "\n".join(
            [
                "# Hero Code tmux bindings",
                "set-option -g history-limit 50000",
                "set-option -g mouse on",
                "bind-key H new-window -n hc-command-center 'hc cc'",
                "bind-key h new-window -n hc-command-center 'hc cc'",
                "bind-key -n C-t split-window -c '#{pane_current_path}'",
                "bind-key PPage copy-mode -u",
                "",
            ]
        )
    )

    tmux_conf = Path.home() / ".tmux.conf"
    source_line = f"source-file {shlex.quote(str(snippet))}"
    _replace_marker_block(
        tmux_conf,
        begin="# >>> hero_code >>>",
        end="# <<< hero_code <<<",
        body=source_line,
    )
    run_tmux(["source-file", str(snippet)], check=False)
    return snippet


def _replace_marker_block(path: Path, *, begin: str, end: str, body: str) -> None:
    """Replace (or insert) a marker-delimited block in `path`.

    Makes the install idempotent and makes an uninstall a one-liner
    (delete everything between the markers, inclusive).
    """
    block = "\n".join([begin, body, end])
    if not path.exists():
        path.write_text(block + "\n")
        return
    existing = path.read_text()
    lines = existing.splitlines()
    try:
        start = lines.index(begin)
        stop = lines.index(end, start)
    except ValueError:
        # No existing block — append.
        sep = "" if existing.endswith("\n") else "\n"
        path.write_text(existing + sep + block + "\n")
        return
    new_lines = lines[:start] + block.splitlines() + lines[stop + 1 :]
    path.write_text("\n".join(new_lines) + ("\n" if existing.endswith("\n") else ""))
