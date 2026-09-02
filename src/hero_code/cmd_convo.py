"""hc convo / hc daemon subcommand handlers."""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

from . import convos, daemon
from .state import StateStore


# Stable per-name color for rendered transcripts. 256-color palette so it
# works in most terminals; we pick distinct hues and avoid greys.
_PALETTE = [
    39,   # bright blue
    214,  # orange
    141,  # purple
    77,   # green
    197,  # magenta
    220,  # gold
    45,   # cyan
    203,  # red
    156,  # lime
    111,  # sky
]


def _color_for(name: str) -> str:
    h = int(hashlib.md5(name.encode()).hexdigest(), 16)
    return _PALETTE[h % len(_PALETTE)].__str__()


def _colorize(text: str, color_code: str, *, bold: bool = False) -> str:
    if not sys.stdout.isatty():
        return text
    prefix = f"\x1b[38;5;{color_code}m"
    if bold:
        prefix = "\x1b[1m" + prefix
    return f"{prefix}{text}\x1b[0m"


def _short_time(iso_ts: str) -> str:
    # 2026-05-18T15:09:25.215315Z → 15:09:25 (local-ish but we display UTC)
    try:
        if iso_ts.endswith("Z"):
            return iso_ts[11:19]
    except Exception:
        pass
    return iso_ts


def _render_message(msg: convos.Message) -> str:
    sender_colored = _colorize(msg.sender, _color_for(msg.sender), bold=True)
    arrow = _colorize("→", "240")  # dim grey
    recip_colored = _colorize(msg.recipient, _color_for(msg.recipient))
    ts = _colorize(_short_time(msg.timestamp), "240")
    # All convo messages are now active interrupts by design — the urgent
    # marker is omitted since it's no longer a per-message distinguishing
    # attribute.
    header = f"{ts}  {sender_colored} {arrow} {recip_colored}"
    body_lines = msg.body.rstrip().splitlines() or [""]
    indented = "\n".join(f"    {line}" for line in body_lines)
    return f"{header}\n{indented}\n"


# --- hc daemon ---


def cmd_daemon(args: argparse.Namespace, store: StateStore) -> int:
    sub = args.daemon_cmd
    if sub == "start":
        try:
            pid = daemon.start()
        except daemon.DaemonError as exc:
            print(f"hc daemon: {exc}", file=sys.stderr)
            return 1
        print(f"hcd started (pid {pid}); log at {daemon.daemon_logfile()}")
        return 0
    if sub == "stop":
        stopped = daemon.stop()
        print("hcd stopped" if stopped else "hcd not running")
        return 0 if stopped else 1
    if sub == "status":
        info = daemon.status()
        if info["running"]:
            print(f"hcd running (pid {info['pid']})")
        else:
            print("hcd not running")
        print(f"  pidfile: {info['pidfile']}")
        print(f"  logfile: {info['logfile']}")
        print(f"  convos:  {info['convo_count']}")
        return 0 if info["running"] else 1
    if sub == "foreground":
        try:
            return daemon.foreground()
        except daemon.DaemonError as exc:
            print(f"hc daemon: {exc}", file=sys.stderr)
            return 1
    raise SystemExit(f"unknown daemon subcommand: {sub!r}")


# --- hc convo ---


def cmd_convo(args: argparse.Namespace, store: StateStore) -> int:
    sub = args.convo_cmd
    if sub == "ls":
        return _convo_ls()
    if sub == "show":
        return _convo_show(args.peer_a, args.peer_b)
    if sub == "watch":
        return _convo_watch(args.peer_a, args.peer_b)
    if sub == "extend":
        return _convo_extend(
            args.peer_a,
            args.peer_b,
            args.rounds,
            summary=args.summary,
            summary_file=args.summary_file,
            open_threads=args.open_thread,
        )
    if sub == "compact":
        return _convo_compact(
            args.peer_a,
            args.peer_b,
            summary=args.summary,
            summary_file=args.summary_file,
            open_threads=args.open_thread,
        )
    if sub == "cleanup":
        return _convo_cleanup(args.peer_a, args.peer_b)
    if sub == "prune":
        return _convo_prune(args.older_than_days)
    raise SystemExit(f"unknown convo subcommand: {sub!r}")


def _convo_ls() -> int:
    dirs = convos.list_all_convo_dirs()
    if not dirs:
        print("(no conversations)")
        return 0
    rows = []
    for convo_root in dirs:
        try:
            a, b = convo_root.name.split("--", 1)
            meta = convos.get_meta(a, b)
            msgs = convos.list_messages(a, b)
        except convos.ConvoError:
            continue
        last_ts = msgs[-1].timestamp if msgs else meta.get("started_at", "")
        rows.append(
            (
                meta["convo_id"],
                str(len(msgs)),
                "unlimited",
                last_ts,
            )
        )
    headers = ("convo", "msgs", "mode", "last_ts")
    widths = [max(len(h), *(len(r[i]) for r in rows)) for i, h in enumerate(headers)]
    print("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print("  ".join(c.ljust(widths[i]) for i, c in enumerate(r)))
    return 0


def _convo_show(peer_a: str, peer_b: str | None) -> int:
    a, b = _resolve_pair(peer_a, peer_b)
    if a is None:
        return 1
    # Reconstruct from message files rather than relying on transcript.log —
    # that way `show` works even when the daemon hasn't been running.
    try:
        msgs = convos.list_messages(a, b)
    except (OSError, convos.ConvoError) as exc:
        print(f"hc convo: {exc}", file=sys.stderr)
        return 1
    for m in msgs:
        sys.stdout.write(_render_message(m))
    return 0


def _convo_watch(peer_a: str, peer_b: str | None) -> int:
    a, b = _resolve_pair(peer_a, peer_b)
    if a is None:
        return 1
    # Read message files directly so `watch` works even if the daemon was
    # never running. Poll the messages/ directory ourselves.
    try:
        convos.get_meta(a, b)
    except (OSError, convos.ConvoError) as exc:
        print(f"hc convo: {exc}", file=sys.stderr)
        return 1
    msg_dir = convos.convo_dir(a, b) / "messages"
    seen: set[str] = set()
    try:
        # Initial backfill
        for m in convos.list_messages(a, b):
            sys.stdout.write(_render_message(m))
            seen.add(m.path.name)
        sys.stdout.flush()
        # Poll
        while True:
            time.sleep(0.4)
            try:
                names = sorted(p.name for p in msg_dir.iterdir() if p.name.endswith(".md") and not p.name.startswith("."))
            except FileNotFoundError:
                continue
            new = [n for n in names if n not in seen]
            if not new:
                continue
            for m in convos.list_messages(a, b):
                if m.path.name in seen:
                    continue
                sys.stdout.write(_render_message(m))
                seen.add(m.path.name)
            sys.stdout.flush()
    except KeyboardInterrupt:
        print()
        return 0


def _convo_extend(
    peer_a: str,
    peer_b: str | None,
    rounds: int,
    *,
    summary: str | None,
    summary_file: Path | None,
    open_threads: list[str],
) -> int:
    if peer_b is None:
        print("hc convo extend requires two agent names", file=sys.stderr)
        return 2
    try:
        checkpoint_summary = _read_summary(summary, summary_file)
        meta = convos.extend_budget(
            peer_a,
            peer_b,
            rounds,
            summary=checkpoint_summary,
            open_threads=open_threads,
            author=_checkpoint_author(peer_a, peer_b),
        )
    except (OSError, convos.ConvoError) as exc:
        print(f"hc convo: {exc}", file=sys.stderr)
        return 1
    if checkpoint_summary is None:
        print(f"{meta['convo_id']} is already unlimited; no checkpoint changed")
    else:
        checkpoint = meta["checkpoint"]
        print(
            f"checkpointed {meta['convo_id']} through message "
            f"{checkpoint['through_msg_id']}; conversation remains unlimited"
        )
    return 0


def _convo_compact(
    peer_a: str,
    peer_b: str,
    *,
    summary: str | None,
    summary_file: Path | None,
    open_threads: list[str],
) -> int:
    try:
        checkpoint_summary = _read_summary(summary, summary_file)
        if checkpoint_summary is None:  # argparse prevents this; protects direct callers.
            raise convos.ConvoError("a summary is required")
        checkpoint = convos.compact_convo(
            peer_a,
            peer_b,
            summary=checkpoint_summary,
            open_threads=open_threads,
            author=_checkpoint_author(peer_a, peer_b),
        )
    except (OSError, convos.ConvoError) as exc:
        print(f"hc convo: {exc}", file=sys.stderr)
        return 1
    print(
        f"compacted {convos.convo_id(peer_a, peer_b)} through "
        f"message {checkpoint.through_msg_id}"
    )
    return 0


def _read_summary(summary: str | None, summary_file: Path | None) -> str | None:
    if summary_file is None:
        return summary
    return summary_file.expanduser().read_text()


def _checkpoint_author(peer_a: str, peer_b: str) -> str:
    caller = os.environ.get("HC_AGENT_NAME", "")
    return caller if caller in (peer_a, peer_b) else peer_a


def _convo_cleanup(peer_a: str, peer_b: str | None) -> int:
    """Delete a specific conversation immediately (mirror of `hc cleanup <session>`).

    Accepts `name1 name2` (in any order) or `name1--name2` as a single arg.
    """
    if peer_b is None and "--" in peer_a:
        peer_a, peer_b = peer_a.split("--", 1)
    if peer_b is None:
        print("hc convo cleanup requires both agent names (or 'a--b')", file=sys.stderr)
        return 2
    try:
        root = convos.convo_dir(peer_a, peer_b)
    except convos.ConvoError as exc:
        print(f"hc convo: {exc}", file=sys.stderr)
        return 1
    if not root.exists():
        print(f"hc convo: no conversation at {root}", file=sys.stderr)
        return 1
    shutil.rmtree(root)
    print(f"removed {root.name}")
    return 0


def _convo_prune(older_than_days: int) -> int:
    del older_than_days
    print(
        "hc convo prune is deprecated because conversations no longer freeze; "
        "use `hc convo cleanup <a> <b>` for explicit deletion"
    )
    return 0


def _resolve_pair(peer_a: str, peer_b: str | None) -> tuple[str | None, str | None]:
    """Accept either a pair, or a single name → find the most recent convo
    involving that name. Returns (None, None) on failure."""
    if peer_b is not None:
        return peer_a, peer_b
    summaries = convos.list_convos_for(peer_a)
    if not summaries:
        print(f"hc convo: no conversations involving {peer_a!r}", file=sys.stderr)
        return None, None
    most_recent = max(summaries, key=lambda s: s.last_ts)
    return peer_a, most_recent.peer
