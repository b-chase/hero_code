"""hc daemon (hcd) — async-convo watcher.

Polls `state_home()/convos/*/messages/` every POLL_INTERVAL seconds. For
each new message file:

  1. Append a formatted line to that convo's `transcript.log`.
  2. Notify the recipient via tmux, then submit the notification as a
     separate Enter command.

The daemon owns `transcript.log` exclusively — message files are still
written by the sender's hc-mcp instance. It records successful active
notification dispatches separately from transcript progress, so a timed-out
tmux client can be retried without blocking unrelated conversations or being
silently forgotten after a restart.

Lifecycle: PID file at `daemon_pidfile()`. Stdlib fork+setsid to detach.
Stop via SIGTERM.
"""

from __future__ import annotations

import os
import re
import signal
import sys
import time
import traceback
from dataclasses import dataclass
from pathlib import Path

from . import convos, tmux
from .config import daemon_dir, daemon_logfile, daemon_pidfile
from .models import Session
from .state import StateStore
from .team_broker import TeamBroker
from .team_dispatch import TeamNotificationDispatcher


POLL_INTERVAL = 0.5  # seconds
NOTIFICATION_RETRY_DELAY_S = 5.0
CLAUDE_TOOL_RECOVERY_WINDOW_S = 600.0
CLAUDE_TOOL_RECOVERY_POLL_S = 2.0
CLAUDE_TOOL_RECOVERY_CAPTURE_LINES = 400

# Opus can occasionally leak its internal XML tool-call representation as
# visible text (often prefixed by "court" or "count") instead of returning a
# structured tool_use block. Claude Code cannot execute that turn, so watch a
# recently notified Claude pane for this exact failure class and issue one
# bounded retry instruction. This is deliberately limited to HC convo tools;
# it is not a general-purpose parser or tool replay mechanism.
_RAW_CLAUDE_HC_CONVO_CALL = re.compile(
    r"(?im)^(?:[^\w<\n]*(?:court|count|call|course)\s*\n)?"
    r"[^\w<\n]*<invoke\s+name=[\"']mcp__hc__convo_(?:read|send)[\"']\s*>"
)
_CLAUDE_TOOL_RECOVERY_PROMPT = (
    "Your previous HC tool call did not execute. Retry the same call now "
    "through Claude's native tool interface. Make the tool call the first "
    "and only action before any explanation; do not write out tool-call markup."
)


@dataclass
class _ClaudeToolRecoveryWatch:
    session: Session
    baseline_raw_call_count: int
    expires_at: float
    next_check_at: float


_CLAUDE_TOOL_RECOVERY_WATCHES: dict[str, _ClaudeToolRecoveryWatch] = {}


class DaemonError(RuntimeError):
    pass


# --- lifecycle ---


def is_running() -> int | None:
    """Return PID if a live daemon is running, else None (and clean stale pidfile)."""
    pidfile = daemon_pidfile()
    if not pidfile.exists():
        return None
    try:
        pid = int(pidfile.read_text().strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        pidfile.unlink(missing_ok=True)
        return None
    except PermissionError:
        return pid  # alive but owned by another user — still treat as running
    return pid


def ensure_running() -> int | None:
    """Return the PID of a live hcd, starting one if needed.

    Idempotent — safe to call from anywhere that creates a new hc session.
    If a daemon is already running, returns its PID without forking. If
    two callers race to start one, the second sees the pidfile written by
    the first and returns that PID.
    """
    pid = is_running()
    if pid is not None:
        return pid
    try:
        return start()
    except DaemonError:
        # Race: someone else started it between our check and our fork.
        return is_running()


def start() -> int:
    if (pid := is_running()) is not None:
        raise DaemonError(f"hcd already running (pid {pid})")
    daemon_dir().mkdir(parents=True, exist_ok=True)
    os.chmod(daemon_dir(), 0o700)
    # Avoid replaying a caller's buffered CLI output into hcd.log after the
    # fork redirects the grandchild's stdio.
    sys.stdout.flush()
    sys.stderr.flush()
    pid = os.fork()
    if pid > 0:
        # parent — wait briefly to confirm child wrote pidfile
        for _ in range(20):
            time.sleep(0.05)
            if daemon_pidfile().exists():
                return int(daemon_pidfile().read_text().strip())
        raise DaemonError("hcd child did not write pidfile in time")
    # child
    os.setsid()
    pid2 = os.fork()
    if pid2 > 0:
        os._exit(0)
    # grandchild — the real daemon
    _redirect_stdio_to_logfile()
    daemon_pidfile().write_text(f"{os.getpid()}\n")
    exit_code = 0
    try:
        run_loop()
    except BaseException:  # grandchild must log and terminate, never resume caller
        traceback.print_exc()
        exit_code = 1
    finally:
        daemon_pidfile().unlink(missing_ok=True)
        os._exit(exit_code)


def stop() -> bool:
    pid = is_running()
    if pid is None:
        return False
    try:
        # hcd calls setsid() before forking, so its process group includes any
        # currently-blocked tmux client. Terminate the group: signalling only
        # hcd can leave subprocess.run() waiting on that client forever.
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except ProcessLookupError:
        daemon_pidfile().unlink(missing_ok=True)
        return False
    # wait briefly for it to clean up
    for _ in range(40):
        time.sleep(0.05)
        if is_running() is None:
            return True
    # last resort
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except ProcessLookupError:
        pass
    daemon_pidfile().unlink(missing_ok=True)
    return True


def status() -> dict:
    pid = is_running()
    base = convos.convos_dir() if hasattr(convos, "convos_dir") else None
    convo_count = len(convos.list_all_convo_dirs())
    return {
        "running": pid is not None,
        "pid": pid,
        "pidfile": str(daemon_pidfile()),
        "logfile": str(daemon_logfile()),
        "convo_count": convo_count,
        "team_broker": bool(pid is not None and (daemon_dir() / "team.sock").exists()),
    }


def foreground() -> int:
    if (pid := is_running()) is not None:
        raise DaemonError(f"hcd already running (pid {pid})")
    daemon_dir().mkdir(parents=True, exist_ok=True)
    daemon_pidfile().write_text(f"{os.getpid()}\n")
    try:
        run_loop()
    finally:
        daemon_pidfile().unlink(missing_ok=True)
    return 0


# --- core loop ---


_TERMINATE = False


def _handle_term(_signo, _frame):
    global _TERMINATE
    _TERMINATE = True


def run_loop() -> None:
    signal.signal(signal.SIGTERM, _handle_term)
    signal.signal(signal.SIGINT, _handle_term)
    cursors: dict[str, str] = {}  # convo_id → last-transcript message timestamp
    retry_after: dict[tuple[str, str], float] = {}
    # Prime cursors from existing transcripts so we don't re-emit on restart.
    for convo_root in convos.list_all_convo_dirs():
        cursors[convo_root.name] = _last_logged_timestamp(convo_root)
    _CLAUDE_TOOL_RECOVERY_WATCHES.clear()
    _log(f"hcd starting, watching {convos.convos_dir()} (initial convos: {len(cursors)})")
    team_broker = None
    try:
        team_broker = TeamBroker()
        team_broker.start()
        team_dispatcher = TeamNotificationDispatcher(team_broker)
        _log(f"HC Team broker listening on {team_broker.socket_path}")
    except Exception as exc:
        team_broker = None
        team_dispatcher = None
        _log(f"HC Team broker unavailable: {type(exc).__name__}: {exc}")
    try:
        while not _TERMINATE:
            try:
                _tick(cursors, retry_after)
            except Exception as exc:
                _log(f"tick error: {type(exc).__name__}: {exc}")
            try:
                _poll_claude_tool_recoveries()
            except Exception as exc:
                _log(f"claude tool recovery error: {type(exc).__name__}: {exc}")
            if team_dispatcher is not None:
                try:
                    team_dispatcher.tick()
                except Exception as exc:
                    _log(f"team dispatch error: {type(exc).__name__}: {exc}")
            if team_broker is not None:
                try:
                    team_broker.poll(POLL_INTERVAL)
                except Exception as exc:
                    _log(f"team broker request error: {type(exc).__name__}: {exc}")
            else:
                time.sleep(POLL_INTERVAL)
    finally:
        if team_broker is not None:
            team_broker.close()
    _log("hcd stopping")


def _tick(
    cursors: dict[str, str], retry_after: dict[tuple[str, str], float] | None = None
) -> None:
    """Append new transcript entries and retry any undelivered notification.

    Transcript progress and notification delivery intentionally have separate
    cursors. A slow or failed tmux client must not block other conversations,
    and an hcd restart must retain knowledge of a message that still needs its
    active prompt.
    """
    if retry_after is None:
        retry_after = {}
    for convo_root in convos.list_all_convo_dirs():
        cid = convo_root.name
        last_seen = cursors.setdefault(cid, "")
        msg_dir = convo_root / "messages"
        if not msg_dir.exists():
            continue
        messages = []
        for path in sorted(msg_dir.iterdir()):
            if not path.name.endswith(".md") or path.name.startswith("."):
                continue
            try:
                msg = convos._parse_message_file(path, convo_id_=cid)
            except convos.ConvoError as exc:
                _log(f"skipping malformed {path}: {exc}")
                continue
            messages.append(msg)
        if not messages:
            continue
        messages.sort(key=lambda msg: msg.timestamp)
        a, b = cid.split("--", 1)
        meta = convos.get_meta(a, b)
        delivered = convos.notification_deliveries(a, b)
        for msg in messages:
            # Compare on the canonical (colon-form) timestamp from frontmatter,
            # NOT the colon-stripped filename — those have different sort order
            # ("2" < ":" in ASCII), which previously caused new messages whose
            # filename-ts sorted below the cursor to be silently skipped.
            if msg.timestamp > last_seen:
                _append_transcript(convo_root, msg, meta)
                last_seen = msg.timestamp

            if msg.timestamp in delivered:
                continue
            key = (cid, msg.timestamp)
            now = time.monotonic()
            if now < retry_after.get(key, 0):
                continue
            if _notify(msg, convo_root):
                convos.mark_notification_delivered(a, b, msg.timestamp)
                delivered.add(msg.timestamp)
                retry_after.pop(key, None)
            else:
                retry_after[key] = now + NOTIFICATION_RETRY_DELAY_S
        cursors[cid] = last_seen


def _last_logged_timestamp(convo_root: Path) -> str:
    """Recover the most recent message timestamp the transcript has already
    emitted, so a daemon restart doesn't double-log existing messages."""
    transcript = convo_root / "transcript.log"
    if not transcript.exists():
        return ""
    text = transcript.read_text()
    if not text:
        return ""
    # transcript lines start with the ISO timestamp
    last = ""
    for line in text.splitlines():
        if not line.strip():
            continue
        ts = line.split()[0] if line.split() else ""
        if ts > last:
            last = ts
    return last


def _append_transcript(convo_root: Path, msg: convos.Message, _meta: dict) -> None:
    line = f"{msg.timestamp}  {msg.sender} → {msg.recipient}  {_oneline(msg.body)}\n"
    transcript = convo_root / "transcript.log"
    with transcript.open("a") as h:
        h.write(line)


def _oneline(body: str) -> str:
    return " ".join(body.split())


def _notify(msg: convos.Message, convo_root: Path) -> bool:
    """Notify the recipient with an active directive, returning dispatch status."""
    store = StateStore()
    try:
        session = store.resolve(msg.recipient)
    except Exception as exc:
        _log(f"cannot notify {msg.recipient}: {exc}")
        return False
    try:
        if not tmux.has_session(session.tmux_session):
            _log(
                f"recipient {msg.recipient} session {session.tmux_session} "
                "not in tmux; skipping"
            )
            return False
        summaries = convos.list_convos_for(msg.recipient)
        unread = next((s.unread_count for s in summaries if s.peer == msg.sender), 1)
        # Active notification: submit a directive that the recipient harness will
        # process as a new turn. Do this as two explicit tmux operations so the
        # submit key cannot be folded into the text payload.
        read_tool, send_tool = _convo_tool_names(session.harness)
        notification = (
            f"You have a message from {msg.sender} "
            f"({unread} unread). Read it with "
            f"`{read_tool} with_agent={msg.sender}` "
            f"and decide whether to respond via `{send_tool}`."
        )
        _log(
            f"notify sender={msg.sender} recipient={msg.recipient} "
            f"harness={session.harness} convo={msg.convo_id} msg_id={msg.msg_id} "
            f"urgent={msg.urgent} unread={unread} chars={len(notification)}"
        )
        delivery = tmux.deliver_text(session, notification, press_enter=True)
        _log(
            f"notify delivery recipient={msg.recipient} msg_id={msg.msg_id} "
            f"status={delivery.submission_status} sent={delivery.sent} "
            f"submit_key_sent={delivery.submit_key_sent} retry={delivery.retry_sent}"
        )
        # A short notification may lack a portable composer rendering that HC
        # can verify. Do not duplicate it merely because verification was
        # unavailable; retry only when no Enter was sent or a known paste/input
        # remained stuck after retry.
        dispatched = delivery.submitted_to_tui or (
            delivery.submit_key_sent
            and delivery.submission_status == "submit_key_sent_unverified"
        )
        if dispatched and session.harness == "claude":
            _arm_claude_tool_recovery(session)
        return dispatched
    except Exception as exc:
        _log(f"notify failed for {msg.recipient}: {exc}")
        return False


def _convo_tool_names(harness: str) -> tuple[str, str]:
    if harness in {"gemini", "antigravity"}:
        return "mcp_hc_convo_read", "mcp_hc_convo_send"
    if harness == "opencode":
        return "hc_convo_read", "hc_convo_send"
    return "mcp__hc__convo_read", "mcp__hc__convo_send"


def _arm_claude_tool_recovery(session: Session) -> None:
    """Watch one recently notified Claude pane for a newly leaked raw call."""
    try:
        pane = tmux.capture_pane(
            session, lines=CLAUDE_TOOL_RECOVERY_CAPTURE_LINES
        )
    except Exception as exc:
        _log(f"cannot arm Claude tool recovery for {session.name}: {exc}")
        return

    now = time.monotonic()
    baseline = _raw_claude_hc_convo_call_count(pane)
    existing = _CLAUDE_TOOL_RECOVERY_WATCHES.get(session.tmux_session)
    if existing is not None:
        # Multiple notifications can queue while Claude is busy. Preserve the
        # lower count so a raw call that appeared between deliveries is not
        # accidentally accepted as the new baseline.
        baseline = min(baseline, existing.baseline_raw_call_count)
    _CLAUDE_TOOL_RECOVERY_WATCHES[session.tmux_session] = (
        _ClaudeToolRecoveryWatch(
            session=session,
            baseline_raw_call_count=baseline,
            expires_at=now + CLAUDE_TOOL_RECOVERY_WINDOW_S,
            next_check_at=now + CLAUDE_TOOL_RECOVERY_POLL_S,
        )
    )
    _log(
        f"armed Claude tool recovery target={session.name} "
        f"baseline_raw_calls={baseline}"
    )


def _poll_claude_tool_recoveries() -> None:
    """Send at most one retry prompt for each armed Claude notification."""
    now = time.monotonic()
    for target, watch in list(_CLAUDE_TOOL_RECOVERY_WATCHES.items()):
        if now >= watch.expires_at:
            _CLAUDE_TOOL_RECOVERY_WATCHES.pop(target, None)
            continue
        if now < watch.next_check_at:
            continue
        watch.next_check_at = now + CLAUDE_TOOL_RECOVERY_POLL_S
        try:
            pane = tmux.capture_pane(
                watch.session, lines=CLAUDE_TOOL_RECOVERY_CAPTURE_LINES
            )
        except Exception as exc:
            _log(f"Claude tool recovery capture failed for {watch.session.name}: {exc}")
            _CLAUDE_TOOL_RECOVERY_WATCHES.pop(target, None)
            continue

        raw_call_count = _raw_claude_hc_convo_call_count(pane)
        if raw_call_count <= watch.baseline_raw_call_count:
            # A bounded pane capture can lose an old match as output scrolls.
            # Lower the baseline so the next newly appended raw call remains
            # detectable without mistaking the surviving old call for one.
            watch.baseline_raw_call_count = raw_call_count
            continue

        # Remove the watch before delivery: regardless of the tmux outcome,
        # this observed malformed turn gets only one automated recovery attempt.
        _CLAUDE_TOOL_RECOVERY_WATCHES.pop(target, None)
        delivery = tmux.deliver_text(
            watch.session,
            _CLAUDE_TOOL_RECOVERY_PROMPT,
            press_enter=True,
        )
        _log(
            f"Claude raw tool-call recovery target={watch.session.name} "
            f"status={delivery.submission_status} sent={delivery.sent} "
            f"submit_key_sent={delivery.submit_key_sent}"
        )


def _raw_claude_hc_convo_call_count(pane: str) -> int:
    return sum(1 for _ in _RAW_CLAUDE_HC_CONVO_CALL.finditer(pane))


# --- io ---


def _redirect_stdio_to_logfile() -> None:
    logfile = daemon_logfile()
    logfile.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(logfile, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(fd, sys.stdout.fileno())
    os.dup2(fd, sys.stderr.fileno())
    os.close(fd)
    # close stdin
    try:
        devnull = os.open(os.devnull, os.O_RDONLY)
        os.dup2(devnull, sys.stdin.fileno())
        os.close(devnull)
    except OSError:
        pass


def _log(line: str) -> None:
    ts = convos.utc_now()
    print(f"[{ts}] {line}", flush=True)
