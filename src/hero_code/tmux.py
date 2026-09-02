from __future__ import annotations

import fcntl
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .models import Session


# Brief pause between pasting literal text and a following submit keystroke.
# Codex/OpenCode TUIs can coalesce a rapid Enter into the preceding paste as a
# newline character instead of firing submit, especially when the target process
# is busy or the payload is long. Keep this intentionally conservative: message
# delivery should be reliable even if it costs a fraction of a second.
_POST_PASTE_ENTER_DELAY_S = 0.35
_POST_SUBMIT_VERIFY_DELAY_S = 0.25
# Codex turns larger literal injections into ``[Pasted Content …]`` composer
# widgets. Those widgets have repeatedly swallowed bounded Enter retries,
# leaving a message visibly present but never submitted. Refuse the unsafe
# operation before touching the pane; callers can put the detail in a repo
# artifact and send its path instead.
_DIRECT_MESSAGE_CHAR_LIMITS = {
    "codex": 1000,
    # prime-agent collapses large injections into a "[paste #N ...]" chip once a
    # message exceeds ~1000 chars or 10 lines; like Codex's paste widget it can
    # swallow an Enter. Newlines are rejected below for this harness: Enter is
    # submit and a newline needs a distinct key, so a literal backslash-n would
    # split one message into several premature turns.
    "prime_agent": 1000,
}
# A wedged tmux client must never hold the convo daemon indefinitely. Normal
# tmux RPCs complete in milliseconds; five seconds leaves room for a busy TUI
# while still bounding recovery time.
_COMMAND_TIMEOUT_S = 5.0
_AGENT_PANE_OPTION = "@hero_code_agent_pane"
_AGENT_PANE_ID_OPTION = "@hero_code_agent_pane_id"


class TmuxError(RuntimeError):
    pass


@dataclass(frozen=True)
class DeliveryResult:
    sent: bool
    submit_key_sent: bool
    submitted_to_tui: bool
    submission_status: str
    retry_sent: bool = False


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


def run_tmux(
    args: list[str], check: bool = True, timeout: float = _COMMAND_TIMEOUT_S
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["tmux", *args],
            check=check,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        command = " ".join(shlex.quote(part) for part in args)
        raise TmuxError(f"tmux {command} timed out after {timeout:g}s") from exc
    except subprocess.CalledProcessError as exc:
        # subprocess's default exception string drops tmux's useful stderr,
        # leaving callers with only "exit status 1".  Surface the underlying
        # reason (for example, a duplicate session name) so a failed restore
        # can be diagnosed and safely retried.
        detail = (exc.stderr or exc.stdout or "").strip()
        suffix = f": {detail}" if detail else ""
        command = " ".join(shlex.quote(part) for part in args)
        raise TmuxError(
            f"tmux {command} failed with exit status {exc.returncode}{suffix}"
        ) from exc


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
    # A detached pane can exit immediately (for example, if its shell binary
    # cannot start). Do not leave HC with a state record for a session that was
    # never actually usable.
    if not has_session(session.tmux_session):
        raise TmuxError(f"tmux session exited during startup: {session.tmux_session}")
    configure_session(session)


def configure_session(session: Session) -> None:
    if not has_session(session.tmux_session):
        return
    run_tmux(["set-option", "-t", session.tmux_session, "history-limit", "50000"])
    run_tmux(["set-option", "-t", session.tmux_session, "mouse", "on"])
    # Pin HC traffic to the pane that launched the agent. A later terminal
    # split can become tmux's active pane, but it must never receive MCP
    # messages, submit keys, or pane captures intended for the agent.
    _agent_pane_target(session)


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


def rename_untracked(old_name: str, new_session: Session) -> None:
    """Adopt an exact-name tmux session into HC without recreating its shell."""
    if has_session(new_session.tmux_session):
        raise TmuxError(f"tmux session already exists: {new_session.tmux_session}")
    run_tmux(["rename-session", "-t", f"={old_name}", new_session.tmux_session])
    configure_session(new_session)


def send_text(session: Session, text: str, enter: bool = True) -> None:
    if not has_session(session.tmux_session):
        raise TmuxError(f"tmux session is not running: {session.tmux_session}")
    if session.harness in {"codex", "claude", "gemini", "antigravity", "opencode", "pi", "prime_agent", "crush"}:
        _send_text_literal(session, text, enter=enter)
        return
    # Paste through a tmux buffer rather than `send-keys -l` so large payloads
    # arrive as one literal paste instead of a long stream of synthetic
    # keystrokes. This still preserves the important safety property: strings
    # like "C-c", "Enter", or "q" are pasted as text, not interpreted as tmux
    # key names. Use a per-call buffer so concurrent sends cannot overwrite a
    # shared buffer before paste-buffer consumes it.
    buffer_name = f"hc-send-{os.getpid()}-{time.monotonic_ns()}"
    run_tmux(["set-buffer", "-b", buffer_name, "--", text])
    try:
        run_tmux(
            [
                "paste-buffer",
                "-d",
                "-b",
                buffer_name,
                "-t",
                _agent_pane_target(session),
            ]
        )
    except Exception:
        run_tmux(["delete-buffer", "-b", buffer_name], check=False)
        raise
    if enter:
        submit_prompt(session)


def validate_delivery_text(session: Session, text: str) -> None:
    """Reject a direct payload that the target TUI cannot submit safely."""
    limit = _DIRECT_MESSAGE_CHAR_LIMITS.get(session.harness)
    if limit is not None and len(text) > limit:
        raise TmuxError(
            f"refusing to inject {len(text)} characters into the "
            f"{session.harness} TUI; the safe direct-message limit is {limit}. "
            "Put longer material in a searchable repository Markdown/YAML "
            "artifact and send its path plus a short request."
        )
    if session.harness == "prime_agent" and ("\n" in text or "\r" in text):
        # prime-agent submits on Enter; a literal newline in a non-bracketed
        # send would fire a submit mid-message and split one payload into
        # several premature turns. Its real newline is a separate key.
        raise TmuxError(
            "refusing to inject a newline into the prime_agent TUI; Enter "
            "submits there. Send a single-line message or point to an artifact."
        )


def deliver_text(session: Session, text: str, *, press_enter: bool = True) -> DeliveryResult:
    """Inject one message without allowing it to merge with a stuck paste.

    Tmux can confirm that it accepted ``send-keys Enter`` but cannot confirm
    that a TUI interpreted the key as "submit". Codex in particular first
    consumes Enter to settle a large ``[Pasted Content …]`` widget. Serialize
    each target pane, refuse to append to a paste already in its composer, and
    retry a still-visible paste exactly once.
    """
    validate_delivery_text(session, text)

    with _delivery_lock(session):
        before = capture_pane(session, lines=20)
        pending_before = _pending_paste_marker(before)

        if not text and press_enter:
            # An explicit empty-body send is a submit-only recovery operation.
            # Never pass it through the text injection path: Codex can render
            # even that as a second paste widget and concatenate it with the
            # message the caller was trying to release.
            submit_prompt(session)
            time.sleep(_POST_SUBMIT_VERIFY_DELAY_S)
            after = capture_pane(session, lines=20)
            pending_after = _pending_paste_marker(after)
            retry_sent = False
            if pending_before and pending_after == pending_before:
                # One Enter can merely settle the paste widget. A second
                # submit is the bounded operator workaround.
                submit_prompt(session)
                time.sleep(_POST_SUBMIT_VERIFY_DELAY_S)
                pending_after = _pending_paste_marker(
                    capture_pane(session, lines=20)
                )
                retry_sent = True
            released = bool(
                pending_before and pending_after != pending_before
            )
            return DeliveryResult(
                sent=True,
                submit_key_sent=True,
                submitted_to_tui=released,
                submission_status=(
                    "released_existing_composer"
                    if released
                    else (
                        "stuck_in_composer"
                        if pending_before
                        else "submit_key_sent_unverified"
                    )
                ),
                retry_sent=retry_sent,
            )

        if pending_before:
            return DeliveryResult(
                sent=False,
                submit_key_sent=False,
                submitted_to_tui=False,
                submission_status="blocked_existing_composer",
            )

        send_text(session, text, enter=False)
        if not press_enter:
            return DeliveryResult(
                sent=True,
                submit_key_sent=False,
                submitted_to_tui=False,
                submission_status="text_injected",
            )

        # Capture after injection: long pastes are rendered as a compact chip,
        # so this is the state whose disappearance proves the composer released
        # it. For short/plain inputs, track the exact body in the last visible
        # input-prompt region.
        injected = capture_pane(session, lines=20)
        pending_marker = _pending_paste_marker(injected)
        pending_plain_text = (
            not pending_marker and _composer_contains_text(injected, text)
        )
        submit_prompt(session)
        time.sleep(_POST_SUBMIT_VERIFY_DELAY_S)
        after = capture_pane(session, lines=20)

        still_pending = bool(
            (pending_marker and _pending_paste_marker(after) == pending_marker)
            or (pending_plain_text and _composer_contains_text(after, text))
        )
        if still_pending:
            # This mirrors the reliable operator workaround: a second bare
            # Enter after the paste widget has settled.
            submit_prompt(session)
            time.sleep(_POST_SUBMIT_VERIFY_DELAY_S)
            after = capture_pane(session, lines=20)
            still_pending = bool(
                (pending_marker and _pending_paste_marker(after) == pending_marker)
                or (pending_plain_text and _composer_contains_text(after, text))
            )
            if still_pending:
                return DeliveryResult(
                    sent=True,
                    submit_key_sent=True,
                    submitted_to_tui=False,
                    submission_status="stuck_in_composer",
                    retry_sent=True,
                )
            return DeliveryResult(
                sent=True,
                submit_key_sent=True,
                submitted_to_tui=True,
                submission_status="submitted_after_retry",
                retry_sent=True,
            )

        # Absence of a paste marker means there is no known stuck-paste state.
        # If the exact body was visible in the input region, its disappearance
        # is also a bounded composer-level verification. This does not claim
        # that the model completed (or even meaningfully began) the turn.
        return DeliveryResult(
            sent=True,
            submit_key_sent=True,
            submitted_to_tui=bool(pending_marker or pending_plain_text),
            submission_status=(
                "submitted_verified"
                if pending_marker or pending_plain_text
                else "submit_key_sent_unverified"
            ),
        )


def _send_text_literal(session: Session, text: str, *, enter: bool) -> None:
    # Codex collapses a large bracketed paste into a composer chip that may not
    # submit when Enter races its settling. Claude/Pi can likewise get stuck in
    # bracketed-paste handling. Send literal characters instead, then submit in
    # a separate tmux command so Enter is never part of the text payload.
    run_tmux(["send-keys", "-l", "-t", _agent_pane_target(session), "--", text])
    if enter:
        submit_prompt(session)


def submit_prompt(session: Session) -> None:
    if not has_session(session.tmux_session):
        raise TmuxError(f"tmux session is not running: {session.tmux_session}")
    # Pause before submit so TUIs don't coalesce it into the pasted text as a
    # newline character. Use tmux's named Enter key rather than the C-m alias:
    # modern TUI input widgets can distinguish high-level key names from raw
    # control characters when running under tmux/terminal keyboard protocols.
    time.sleep(_POST_PASTE_ENTER_DELAY_S)
    run_tmux(["send-keys", "-t", _agent_pane_target(session), "Enter"])


def _agent_pane_target(session: Session) -> str:
    """Return the stable pane id for HC traffic, migrating older sessions.

    Pane ids are used instead of a session target because tmux resolves a bare
    session name to whichever pane is currently active. The session-level id
    also lets us fail closed if the original agent pane exits while another
    shell pane remains.
    """
    result = run_tmux(
        [
            "list-panes",
            "-s",
            "-t",
            session.tmux_session,
            "-F",
            "#{pane_id}\t#{@hero_code_agent_pane}\t"
            "#{@hero_code_agent_pane_id}\t#{pane_start_command}",
        ]
    )
    panes: list[tuple[str, str, str, str]] = []
    for line in result.stdout.splitlines():
        fields = line.split("\t", 3)
        if len(fields) == 4:
            panes.append((fields[0], fields[1], fields[2], fields[3]))
    if not panes:
        raise TmuxError(f"tmux session has no panes: {session.tmux_session}")

    recorded_ids = {pane[2] for pane in panes if pane[2]}
    if len(recorded_ids) > 1:
        raise TmuxError(
            f"conflicting agent pane ids in tmux session: {session.tmux_session}"
        )
    if recorded_ids:
        recorded_id = next(iter(recorded_ids))
        if any(pane_id == recorded_id for pane_id, *_ in panes):
            return recorded_id
        raise TmuxError(
            f"original agent pane {recorded_id} is no longer running in "
            f"tmux session {session.tmux_session}; refusing to target another pane"
        )

    marked = [pane_id for pane_id, marker, _, _ in panes if marker == "1"]
    if len(marked) == 1:
        _record_agent_pane(session, marked[0])
        return marked[0]
    if len(marked) > 1:
        raise TmuxError(
            f"multiple panes are marked as the agent in tmux session: "
            f"{session.tmux_session}"
        )

    identity = f"HC_TMUX_SESSION={session.tmux_session}"
    launched_for_session = [
        pane_id for pane_id, _, _, start_command in panes if identity in start_command
    ]
    if len(launched_for_session) == 1:
        _record_agent_pane(session, launched_for_session[0])
        return launched_for_session[0]
    if len(panes) == 1:
        # Compatibility migration for adopted and pre-marker HC sessions.
        _record_agent_pane(session, panes[0][0])
        return panes[0][0]
    raise TmuxError(
        f"cannot safely identify the original agent pane in tmux session "
        f"{session.tmux_session}"
    )


def _record_agent_pane(session: Session, pane_id: str) -> None:
    run_tmux(
        ["set-option", "-t", session.tmux_session, _AGENT_PANE_ID_OPTION, pane_id]
    )
    run_tmux(["set-option", "-p", "-t", pane_id, _AGENT_PANE_OPTION, "1"])


_PASTE_MARKER_RE = re.compile(
    r"\[(?:Pasted Content \d+ chars|Pasted text(?: #[^\]]+)?)\]",
    re.IGNORECASE,
)


def _pending_paste_marker(pane: str) -> str | None:
    """Return a paste widget still attached to a visible input prompt."""
    lines = pane.splitlines()
    prompt_index = None
    for index, line in enumerate(lines):
        if line.lstrip().startswith(("›", "❯")):
            prompt_index = index
    if prompt_index is None:
        return None
    # Long composer widgets may wrap onto continuation lines. Search the last
    # visible prompt region rather than requiring the marker and prompt glyph
    # to share one physical terminal line.
    match = _PASTE_MARKER_RE.search("\n".join(lines[prompt_index:]))
    return match.group(0) if match else None


def _composer_contains_text(pane: str, text: str) -> bool:
    """Whether the last visible TUI prompt region still contains ``text``."""
    if not text.strip():
        return False
    lines = pane.splitlines()
    prompt_index = None
    for index, line in enumerate(lines):
        if line.lstrip().startswith(("›", "❯")):
            prompt_index = index
    if prompt_index is None:
        return False
    region = " ".join(" ".join(lines[prompt_index:]).split())
    needle = " ".join(text.split())
    return needle in region


@contextmanager
def _delivery_lock(session: Session) -> Iterator[None]:
    """Serialize independent HC senders targeting the same tmux pane."""
    digest = hashlib.sha256(session.tmux_session.encode()).hexdigest()[:20]
    root = Path(
        os.environ.get(
            "HC_DELIVERY_LOCK_HOME",
            f"/tmp/hero-code-delivery-locks-{os.getuid()}",
        )
    )
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / f"{digest}.lock"
    with path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def capture_pane(
    session: Session, lines: int = 30, *, preserve_styles: bool = False
) -> str:
    """Return the last `lines` non-trailing-blank lines of the session's pane.

    Read-only peek at what an agent is currently displaying — the operator
    answer to "is it stuck, generating, or waiting at a prompt?" without
    attaching to the pane.
    """
    if not has_session(session.tmux_session):
        raise TmuxError(f"tmux session is not running: {session.tmux_session}")
    if lines < 1:
        raise TmuxError(f"lines must be >= 1; got {lines}")
    args = ["capture-pane"]
    if preserve_styles:
        args.append("-e")
    args.extend(["-p", "-t", _agent_pane_target(session)])
    result = run_tmux(args)
    captured = result.stdout.splitlines()
    while captured and not captured[-1].strip():
        captured.pop()
    return "\n".join(captured[-lines:])


def split_shell_here() -> None:
    pane_path = run_tmux(["display-message", "-p", "#{pane_current_path}"]).stdout.strip()
    run_tmux(["split-window", "-c", pane_path])


def install_tmux_config() -> Path:
    # tmux keeps a server-wide environment that can outlive the shell which
    # installed Hero Code.  Resolve the entry point now so a stale tmux PATH
    # cannot make the command-center window flash and immediately exit 127.
    hc_command = shlex.join([shutil.which("hc") or "hc", "cc"])
    snippet_dir = Path.home() / ".config" / "hero_code"
    snippet_dir.mkdir(parents=True, exist_ok=True)
    snippet = snippet_dir / "tmux.conf"
    snippet.write_text(
        "\n".join(
            [
                "# Hero Code tmux bindings",
                "set-option -g history-limit 50000",
                "set-option -g mouse on",
                f"bind-key H new-window -n hc-command-center {shlex.quote(hc_command)}",
                f"bind-key h new-window -n hc-command-center {shlex.quote(hc_command)}",
                "bind-key b switch-client -l",
                "unbind-key -n -q C-t",
                "bind-key -n C-S-t split-window -c '#{pane_current_path}'",
                "bind-key -n M-t split-window -c '#{pane_current_path}'",
                "bind-key T split-window -c '#{pane_current_path}'",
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
