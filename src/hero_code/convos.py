"""File-backed async agent-to-agent conversations.

Each conversation is a directory under `state_home()/convos/` keyed by the
sorted pair of participant names (e.g. `alice--bob`). Inside:

    meta.json        — participants, unlimited-mode compatibility, timestamps
    cursors.json     — versioned per-agent last-read message ID
    checkpoint.json  — replace-only cumulative semantic checkpoint
    transcript.log   — daemon-maintained human-readable chronological log
    messages/        — one markdown-with-frontmatter file per message

Writes through this module are atomic (tmp + rename) and serialized via an
fcntl lock on `<convo>/.lock`, mirroring the pattern from `state.py`.

This module knows nothing about MCP, tmux, or daemons. It is the data
model only; callers (mcp_server, daemon, cli) compose around it.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from .config import convos_dir


# Retained for source compatibility with older callers. Conversations are no
# longer budgeted; ``create_convo`` accepts but ignores its legacy ``budget``
# argument.
DEFAULT_BUDGET = 10
# A large finite value lets MCP processes that imported the old decrementing
# implementation continue safely during a rolling restart. New code never
# decrements it and exposes ``unlimited`` rather than this sentinel.
ROLLING_UNLIMITED_BUDGET = 2_147_483_647
DEFAULT_READ_LIMIT = 5
MAX_READ_LIMIT = 50
MAX_INLINE_MESSAGE_CHARS = 8000
DEFAULT_READ_CHAR_LIMIT = 8000
MAX_READ_CHAR_LIMIT = 64000
MIN_CHECKPOINT_SUMMARY = 40
MAX_CHECKPOINT_SUMMARY = 2400
MAX_OPEN_THREADS = 6
MAX_OPEN_THREAD_LENGTH = 300
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_NOTIFICATION_LEDGER = "notifications.json"


class ConvoError(RuntimeError):
    pass


class ConvoNotFound(ConvoError):
    pass


class ConvoExists(ConvoError):
    pass


class BudgetExhausted(ConvoError):
    """Deprecated compatibility exception; unlimited conversations never raise it."""

    pass


class InvalidParticipants(ConvoError):
    pass


@dataclass(frozen=True)
class Message:
    convo_id: str
    msg_id: int
    sender: str
    recipient: str
    timestamp: str
    budget_remaining_after: int
    body: str
    path: Path
    urgent: bool = False


@dataclass(frozen=True)
class ConvoSummary:
    convo_id: str
    peer: str
    last_ts: str
    unread_count: int
    message_count: int
    budget_remaining: int
    frozen: bool
    unlimited: bool = True


@dataclass(frozen=True)
class ConvoCheckpoint:
    summary: str
    open_threads: tuple[str, ...]
    through_msg_id: int
    author: str
    updated_at: str


def convo_id(a: str, b: str) -> str:
    _validate_name(a)
    _validate_name(b)
    if a == b:
        raise InvalidParticipants(f"cannot start a conversation with yourself ({a!r})")
    return "--".join(sorted([a, b]))


def convo_dir(a: str, b: str) -> Path:
    return convos_dir() / convo_id(a, b)


def messages_dir(a: str, b: str) -> Path:
    return convo_dir(a, b) / "messages"


def create_convo(
    initiator: str,
    peer: str,
    budget: int | None = DEFAULT_BUDGET,
) -> dict:
    """Create an unlimited conversation.

    ``budget`` is accepted and ignored so cached MCP schemas and older CLI
    callers can roll forward without breaking.
    """
    del budget
    cid = convo_id(initiator, peer)
    root = convos_dir() / cid
    if root.exists():
        raise ConvoExists(f"conversation {cid} already exists at {root}")
    _ensure_state_home_perms()
    root.mkdir(parents=True)
    os.chmod(root, 0o700)
    (root / "messages").mkdir()
    (root / "transcript.log").write_text("")
    now = utc_now()
    meta = {
        "convo_id": cid,
        "participants": sorted([initiator, peer]),
        "started_by": initiator,
        "started_at": now,
        "updated_at": now,
        "unlimited": True,
        "budget_initial": ROLLING_UNLIMITED_BUDGET,
        "budget_remaining": ROLLING_UNLIMITED_BUDGET,
        "msg_counter": 0,
        "frozen": False,
    }
    _write_json_atomic(root / "meta.json", meta)
    _write_json_atomic(
        root / "cursors.json",
        {
            "version": 2,
            "read_through": {initiator: 0, peer: 0},
            # Retain legacy timestamps during the rolling upgrade so MCP
            # processes that loaded pre-v2 code keep working until restart.
            initiator: "",
            peer: "",
        },
    )
    return meta


def get_meta(a: str, b: str) -> dict:
    root = convo_dir(a, b)
    path = root / "meta.json"
    if not path.exists():
        raise ConvoNotFound(f"no conversation {convo_id(a, b)} at {root}")
    with _locked(root):
        meta = _read_json(path)
        if _mark_unlimited_meta(meta):
            _write_json_atomic(path, meta)
        return meta


def write_message(sender: str, peer: str, body: str, urgent: bool = False) -> Message:
    """Atomically assign a message ID and timestamp, then write the message.

    `urgent` is persisted in the message frontmatter for compatibility with
    older message files. The daemon now treats all convo notifications as
    active interrupts.

    Conversations are unlimited. Inline payload and explicit read-page bounds
    remain independent transport/context safeguards.
    """
    body = validate_inline_message(body)
    cid = convo_id(sender, peer)
    root = convos_dir() / cid
    if not root.exists():
        raise ConvoNotFound(f"no conversation {cid}; call create_convo first")
    with _locked(root):
        meta = _read_json(root / "meta.json")
        _mark_unlimited_meta(meta)
        msg_id = meta["msg_counter"] + 1
        meta["msg_counter"] = msg_id
        now = utc_now()
        meta["updated_at"] = now
        budget_after = ROLLING_UNLIMITED_BUDGET
        _write_json_atomic(root / "meta.json", meta)
        msg_path = _write_message_file(
            root / "messages",
            sender=sender,
            recipient=peer,
            timestamp=now,
            msg_id=msg_id,
            budget_remaining_after=budget_after,
            body=body,
            urgent=urgent,
        )
        return Message(
            convo_id=cid,
            msg_id=msg_id,
            sender=sender,
            recipient=peer,
            timestamp=now,
            budget_remaining_after=budget_after,
            body=body,
            path=msg_path,
            urgent=urgent,
        )


def list_messages(a: str, b: str, since: str | None = None) -> list[Message]:
    root = convo_dir(a, b)
    msg_dir = root / "messages"
    if not msg_dir.exists():
        raise ConvoNotFound(f"no conversation {convo_id(a, b)}")
    out: list[Message] = []
    for path in sorted(msg_dir.iterdir()):
        if not path.name.endswith(".md") or path.name.startswith("."):
            continue
        try:
            msg = _parse_message_file(path, convo_id_=convo_id(a, b))
        except ConvoError:
            # Message directories are an internal transport, but an agent may
            # still write a Markdown file there by mistake. Keep one malformed
            # artifact from hiding every later valid message in the thread.
            continue
        if since and msg.timestamp <= since:
            continue
        out.append(msg)
    out.sort(key=lambda item: item.msg_id)
    return out


def message_page(
    a: str,
    b: str,
    *,
    before_msg_id: int | None = None,
    limit: int = DEFAULT_READ_LIMIT,
) -> list[Message]:
    """Return one archive page in chronological order.

    ``before_msg_id`` is exclusive. With no boundary this returns the most
    recent page. Archive reads deliberately never alter either participant's
    unread cursor.
    """
    limit = validate_read_limit(limit)
    msgs = list_messages(a, b)
    if before_msg_id is not None:
        if before_msg_id < 1:
            raise ConvoError(f"before_msg_id must be >= 1; got {before_msg_id}")
        msgs = [m for m in msgs if m.msg_id < before_msg_id]
    return msgs[-limit:]


def get_checkpoint(a: str, b: str) -> ConvoCheckpoint | None:
    path = convo_dir(a, b) / "checkpoint.json"
    return _checkpoint_from_path(path)


def compact_convo(
    a: str,
    b: str,
    *,
    summary: str,
    open_threads: list[str] | tuple[str, ...] | None = None,
    author: str,
) -> ConvoCheckpoint:
    """Replace the cumulative checkpoint through the current latest message."""
    root = convo_dir(a, b)
    if not root.exists():
        raise ConvoNotFound(f"no conversation {convo_id(a, b)}")
    with _locked(root):
        meta = _read_json(root / "meta.json")
        return _write_checkpoint_locked(
            root,
            meta,
            summary=summary,
            open_threads=open_threads,
            author=author,
        )


def extend_budget(
    a: str,
    b: str,
    rounds: int,
    *,
    summary: str | None = None,
    open_threads: list[str] | tuple[str, ...] | None = None,
    author: str | None = None,
    require_checkpoint: bool = False,
) -> dict:
    """Compatibility alias for optionally refreshing a semantic checkpoint.

    Conversations are already unlimited, so ``rounds``, ``require_checkpoint``,
    and the old refill semantics are intentionally ignored.
    """
    del rounds, require_checkpoint
    root = convo_dir(a, b)
    if not root.exists():
        raise ConvoNotFound(f"no conversation {convo_id(a, b)}")
    with _locked(root):
        meta = _read_json(root / "meta.json")
        checkpoint = _checkpoint_from_path(root / "checkpoint.json")
        if summary is not None:
            checkpoint = _write_checkpoint_locked(
                root,
                meta,
                summary=summary,
                open_threads=open_threads,
                author=author or a,
            )
        _mark_unlimited_meta(meta)
        meta["updated_at"] = utc_now()
        _write_json_atomic(root / "meta.json", meta)
        if checkpoint is not None:
            meta["checkpoint"] = _checkpoint_payload(checkpoint)
        return meta


def freeze(a: str, b: str) -> dict:
    """Deprecated no-op retained for callers from the budgeted implementation."""
    root = convo_dir(a, b)
    if not root.exists():
        raise ConvoNotFound(f"no conversation {convo_id(a, b)}")
    with _locked(root):
        meta = _read_json(root / "meta.json")
        _mark_unlimited_meta(meta)
        meta["updated_at"] = utc_now()
        _write_json_atomic(root / "meta.json", meta)
        return meta


def read_cursor(viewer: str, peer: str) -> int:
    root = convo_dir(viewer, peer)
    if not root.exists():
        return 0
    with _locked(root):
        cursors, migrated = _load_cursor_state(root)
        if migrated:
            _write_json_atomic(root / "cursors.json", cursors)
        return int(cursors["read_through"].get(viewer, 0))


def set_cursor(viewer: str, peer: str, msg_id: int) -> None:
    root = convo_dir(viewer, peer)
    if not root.exists():
        raise ConvoNotFound(f"no conversation {convo_id(viewer, peer)}")
    if msg_id < 0:
        raise ConvoError(f"message cursor must be >= 0; got {msg_id}")
    with _locked(root):
        cursors, changed = _load_cursor_state(root)
        # Cursors only advance — guard against accidental rewind.
        prev = int(cursors["read_through"].get(viewer, 0))
        if msg_id > prev:
            cursors["read_through"][viewer] = msg_id
            timestamp = next(
                (
                    message.timestamp
                    for message in _messages_from_root(root)
                    if message.msg_id == msg_id
                ),
                "",
            )
            if timestamp:
                cursors[viewer] = timestamp
            changed = True
        if changed:
            _write_json_atomic(root / "cursors.json", cursors)


def notification_deliveries(a: str, b: str) -> set[str]:
    """Return notification timestamps already dispatched by hcd.

    The ledger is separate from ``transcript.log``: a transcript line means a
    message was observed, while this record means its active tmux notification
    was actually submitted. Existing conversations seed the ledger from their
    historical transcript once, so upgrading does not replay old traffic.
    """
    root = convo_dir(a, b)
    if not root.exists():
        raise ConvoNotFound(f"no conversation {convo_id(a, b)}")
    with _locked(root):
        return set(_notification_ledger(root)["delivered"])


def mark_notification_delivered(a: str, b: str, timestamp: str) -> None:
    """Durably mark one message's active notification as dispatched."""
    root = convo_dir(a, b)
    if not root.exists():
        raise ConvoNotFound(f"no conversation {convo_id(a, b)}")
    with _locked(root):
        ledger = _notification_ledger(root)
        delivered = set(ledger["delivered"])
        if timestamp in delivered:
            return
        delivered.add(timestamp)
        _write_json_atomic(
            root / _NOTIFICATION_LEDGER,
            {"version": 1, "delivered": sorted(delivered)},
        )


def list_convos_for(agent: str) -> list[ConvoSummary]:
    _validate_name(agent)
    base = convos_dir()
    if not base.exists():
        return []
    out: list[ConvoSummary] = []
    for entry in sorted(base.iterdir()):
        if not entry.is_dir():
            continue
        parts = entry.name.split("--")
        if len(parts) != 2 or agent not in parts:
            continue
        peer = parts[1] if parts[0] == agent else parts[0]
        try:
            meta = get_meta(*parts)
        except (ConvoError, OSError, json.JSONDecodeError):
            continue
        msgs = list_messages(agent, peer)
        cursor = read_cursor(agent, peer)
        unread = sum(1 for m in msgs if m.msg_id > cursor and m.sender != agent)
        last_ts = msgs[-1].timestamp if msgs else meta.get("started_at", "")
        out.append(
            ConvoSummary(
                convo_id=meta["convo_id"],
                peer=peer,
                last_ts=last_ts,
                unread_count=unread,
                message_count=len(msgs),
                budget_remaining=meta["budget_remaining"],
                frozen=meta["frozen"],
                unlimited=True,
            )
        )
    return out


def migrate_all_unlimited() -> int:
    """Thaw every existing conversation for a rolling process restart.

    The compatibility sentinel prevents still-running old MCP processes from
    exhausting a conversation before their harness is restarted.
    """
    changed = 0
    for root in list_all_convo_dirs():
        path = root / "meta.json"
        try:
            with _locked(root):
                meta = _read_json(path)
                if _mark_unlimited_meta(meta):
                    _write_json_atomic(path, meta)
                    changed += 1
        except (OSError, json.JSONDecodeError):
            continue
    return changed


def _mark_unlimited_meta(meta: dict[str, Any]) -> bool:
    """Normalize legacy budget metadata while old processes are still live."""
    desired = {
        "unlimited": True,
        "budget_initial": ROLLING_UNLIMITED_BUDGET,
        "budget_remaining": ROLLING_UNLIMITED_BUDGET,
        "frozen": False,
    }
    changed = any(meta.get(key) != value for key, value in desired.items())
    meta.update(desired)
    return changed


def list_all_convo_dirs() -> list[Path]:
    """Daemon helper: every existing convo dir."""
    base = convos_dir()
    if not base.exists():
        return []
    return sorted(p for p in base.iterdir() if p.is_dir() and "--" in p.name)


def utc_now() -> str:
    # Microsecond precision is intentional — lets two messages written in the
    # same second sort deterministically by filename.
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def validate_read_limit(limit: int) -> int:
    if not 1 <= limit <= MAX_READ_LIMIT:
        raise ConvoError(f"limit must be between 1 and {MAX_READ_LIMIT}; got {limit}")
    return limit


def validate_read_char_limit(max_chars: int) -> int:
    if not 1 <= max_chars <= MAX_READ_CHAR_LIMIT:
        raise ConvoError(
            f"max_chars must be between 1 and {MAX_READ_CHAR_LIMIT}; got {max_chars}"
        )
    return max_chars


def validate_inline_message(body: str, *, allow_empty: bool = False) -> str:
    """Validate bounded inline traffic without silently truncating it."""
    if not body.strip() and not allow_empty:
        raise ConvoError("message body is empty")
    if len(body) > MAX_INLINE_MESSAGE_CHARS:
        raise ConvoError(
            f"inline message is {len(body)} characters; maximum is "
            f"{MAX_INLINE_MESSAGE_CHARS} (about 2,000 tokens). Put the detailed "
            "material in a searchable repository Markdown or YAML file, then "
            "send a short outcome, the file path, and the exact question or action."
        )
    return body


def bounded_messages(
    messages: list[Message],
    *,
    limit: int = DEFAULT_READ_LIMIT,
    max_chars: int = DEFAULT_READ_CHAR_LIMIT,
) -> list[Message]:
    """Return the oldest prefix fitting both item and inline-character bounds."""
    limit = validate_read_limit(limit)
    max_chars = validate_read_char_limit(max_chars)
    shown: list[Message] = []
    used = 0
    for message in messages:
        if len(shown) >= limit:
            break
        size = len(message.body)
        if shown and used + size > max_chars:
            break
        # Legacy messages may predate MAX_INLINE_MESSAGE_CHARS. Return one
        # oversized first item rather than making the cursor impossible to
        # advance, while reporting its actual size to the caller.
        shown.append(message)
        used += size
        if used >= max_chars:
            break
    return shown


# --- internals ---


def _validate_name(name: str) -> None:
    if not NAME_RE.fullmatch(name):
        raise InvalidParticipants(
            f"invalid agent name {name!r}: must start with a letter and contain "
            "only letters, numbers, underscores, and hyphens"
        )


def _ensure_state_home_perms() -> None:
    base = convos_dir()
    base.mkdir(parents=True, exist_ok=True)
    os.chmod(base, 0o700)


def _load_cursor_state(root: Path) -> tuple[dict[str, Any], bool]:
    """Load cursor v2, migrating timestamp-based legacy state in place."""
    path = root / "cursors.json"
    try:
        raw = _read_json(path)
    except (OSError, json.JSONDecodeError):
        raw = {}
    try:
        meta = _read_json(root / "meta.json")
        participants = list(meta.get("participants", []))
    except (OSError, json.JSONDecodeError):
        participants = []
    msgs = _messages_from_root(root)
    if raw.get("version") == 2 and isinstance(raw.get("read_through"), dict):
        changed = False
        read_through = raw["read_through"]
        for participant in participants:
            legacy_ts = str(raw.get(participant, "") or "")
            legacy_id = max(
                (m.msg_id for m in msgs if legacy_ts and m.timestamp <= legacy_ts),
                default=0,
            )
            current_id = int(read_through.get(participant, 0))
            if legacy_id > current_id:
                read_through[participant] = legacy_id
                changed = True
            if participant not in raw:
                current = next(
                    (m.timestamp for m in msgs if m.msg_id == current_id), ""
                )
                raw[participant] = current
                changed = True
        return raw, changed

    migrated: dict[str, int] = {}
    for participant in participants:
        legacy_value = raw.get(participant, "")
        if isinstance(legacy_value, int):
            migrated[participant] = max(0, legacy_value)
            continue
        legacy_ts = str(legacy_value or "")
        migrated[participant] = max(
            (m.msg_id for m in msgs if legacy_ts and m.timestamp <= legacy_ts),
            default=0,
        )
    compatible = {"version": 2, "read_through": migrated}
    for participant in participants:
        compatible[participant] = str(raw.get(participant, "") or "")
    return compatible, True


def _messages_from_root(root: Path) -> list[Message]:
    msg_dir = root / "messages"
    if not msg_dir.exists():
        return []
    out = []
    for path in sorted(msg_dir.iterdir()):
        if path.suffix == ".md" and not path.name.startswith("."):
            try:
                out.append(_parse_message_file(path, convo_id_=root.name))
            except ConvoError:
                continue
    return out


def _checkpoint_from_path(path: Path) -> ConvoCheckpoint | None:
    if not path.exists():
        return None
    try:
        data = _read_json(path)
        return ConvoCheckpoint(
            summary=str(data["summary"]),
            open_threads=tuple(str(item) for item in data.get("open_threads", [])),
            through_msg_id=int(data["through_msg_id"]),
            author=str(data["author"]),
            updated_at=str(data["updated_at"]),
        )
    except (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError) as exc:
        raise ConvoError(f"malformed conversation checkpoint at {path}: {exc}") from exc


def _write_checkpoint_locked(
    root: Path,
    meta: dict[str, Any],
    *,
    summary: str,
    open_threads: list[str] | tuple[str, ...] | None,
    author: str,
) -> ConvoCheckpoint:
    participants = meta.get("participants", [])
    if author not in participants:
        raise InvalidParticipants(f"checkpoint author {author!r} is not in the conversation")
    clean_summary = " ".join(summary.split())
    if not MIN_CHECKPOINT_SUMMARY <= len(clean_summary) <= MAX_CHECKPOINT_SUMMARY:
        raise ConvoError(
            f"summary must be {MIN_CHECKPOINT_SUMMARY}–{MAX_CHECKPOINT_SUMMARY} characters"
        )
    clean_threads = tuple(" ".join(item.split()) for item in (open_threads or []))
    if len(clean_threads) > MAX_OPEN_THREADS:
        raise ConvoError(f"at most {MAX_OPEN_THREADS} open threads are allowed")
    if any(not item or len(item) > MAX_OPEN_THREAD_LENGTH for item in clean_threads):
        raise ConvoError(
            f"each open thread must be 1–{MAX_OPEN_THREAD_LENGTH} characters"
        )
    checkpoint = ConvoCheckpoint(
        summary=clean_summary,
        open_threads=clean_threads,
        through_msg_id=int(meta.get("msg_counter", 0)),
        author=author,
        updated_at=utc_now(),
    )
    _write_json_atomic(root / "checkpoint.json", _checkpoint_payload(checkpoint))
    return checkpoint


def _checkpoint_payload(checkpoint: ConvoCheckpoint) -> dict[str, Any]:
    return {
        "version": 1,
        "summary": checkpoint.summary,
        "open_threads": list(checkpoint.open_threads),
        "through_msg_id": checkpoint.through_msg_id,
        "author": checkpoint.author,
        "updated_at": checkpoint.updated_at,
    }


def _notification_ledger(root: Path) -> dict[str, list[str]]:
    """Load or bootstrap hcd's durable notification-dispatch ledger."""
    path = root / _NOTIFICATION_LEDGER
    try:
        data = _read_json(path)
        delivered = data.get("delivered")
        if isinstance(delivered, list) and all(isinstance(item, str) for item in delivered):
            return {"version": 1, "delivered": delivered}
    except (OSError, json.JSONDecodeError):
        pass

    # A legacy transcript records messages hcd had already observed before the
    # ledger existed. Treat those as dispatched once on upgrade; later writes
    # are recorded only after tmux notification succeeds.
    delivered = _transcript_timestamps(root)
    ledger = {"version": 1, "delivered": delivered}
    _write_json_atomic(path, ledger)
    return ledger


def _transcript_timestamps(root: Path) -> list[str]:
    try:
        lines = (root / "transcript.log").read_text().splitlines()
    except OSError:
        return []
    return sorted(
        {
            line.split(maxsplit=1)[0]
            for line in lines
            if line.strip() and line.split(maxsplit=1)
        }
    )


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text())


def _write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as h:
        h.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def _write_message_file(
    msgs_dir: Path,
    *,
    sender: str,
    recipient: str,
    timestamp: str,
    msg_id: int,
    budget_remaining_after: int,
    body: str,
    urgent: bool = False,
) -> Path:
    # Filename: sortable timestamp + sender. Replace ':' which Linux allows but
    # is ugly in directory listings.
    safe_ts = timestamp.replace(":", "")
    final_name = f"{safe_ts}-{sender}.md"
    final_path = msgs_dir / final_name
    tmp_path = msgs_dir / f".tmp-{uuid.uuid4().hex}"
    frontmatter = (
        "---\n"
        f"from: {sender}\n"
        f"to: {recipient}\n"
        f"timestamp: {timestamp}\n"
        f"msg_id: {msg_id}\n"
        f"budget_remaining_after: {budget_remaining_after}\n"
        f"urgent: {'true' if urgent else 'false'}\n"
        "---\n"
    )
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as h:
        h.write(frontmatter)
        h.write(body)
        if not body.endswith("\n"):
            h.write("\n")
    os.chmod(tmp_path, 0o600)
    tmp_path.replace(final_path)
    return final_path


_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n(.*)$", re.DOTALL)


def _parse_message_file(path: Path, *, convo_id_: str) -> Message:
    try:
        text = path.read_text()
    except (OSError, UnicodeError) as exc:
        raise ConvoError(f"malformed message file {path}: {exc}") from exc
    m = _FRONTMATTER_RE.match(text)
    if not m:
        raise ConvoError(f"malformed message file {path}: no frontmatter")
    meta: dict[str, Any] = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        meta[k.strip()] = v.strip()
    body = m.group(2)
    try:
        msg_id = int(meta["msg_id"])
        sender = meta["from"]
        recipient = meta["to"]
        timestamp = meta["timestamp"]
        budget_remaining_after = int(meta["budget_remaining_after"])
        if msg_id < 1 or not sender or not recipient or not timestamp:
            raise ValueError("required message metadata is empty or out of range")
    except (KeyError, TypeError, ValueError) as exc:
        raise ConvoError(f"malformed message file {path}: {exc}") from exc
    urgent = meta.get("urgent", "false").strip().lower() == "true"
    return Message(
        convo_id=convo_id_,
        msg_id=msg_id,
        sender=sender,
        recipient=recipient,
        timestamp=timestamp,
        budget_remaining_after=budget_remaining_after,
        body=body,
        path=path,
        urgent=urgent,
    )
