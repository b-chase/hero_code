from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from .config import prime_agent_session_path, state_home
from .models import NAME_RE, Harness, Session


class StateError(RuntimeError):
    pass


class NotFound(StateError):
    pass


class DuplicateName(StateError):
    pass


@dataclass(frozen=True)
class HistoricalSession:
    """A directory-scoped summary of a session observed by HC."""

    name: str
    harness: Harness
    directory: str
    first_seen: str
    last_seen: str
    observations: int
    active_now: bool


HOME_SESSION_NAME = "home"
HOME_SESSION_NUMBER = 1

# A focus is a compact operational byline, not a handoff transcript. Every
# list surface presents it beside the agent name, so it must stay scannable.
FOCUS_MIN_LENGTH = 24
FOCUS_MAX_LENGTH = 160
FOCUS_DISPLAY_LENGTH = 120
FOCUS_NEEDS_DETAIL = "Focus needs detail: name current work → next checkpoint."


def default_focus(name: str, harness: Harness) -> str:
    """Return a useful initial byline until the owner reports real work."""
    if name == HOME_SESSION_NAME:
        return "Home shell: ready for regular terminal work."
    if harness == "shell":
        return "Shell: ready for terminal work; update focus when it takes ownership."
    return "Starting: establish the task → set a concrete focus byline."


def normalize_focus(focus: str) -> str:
    """Validate and canonicalize a session's one-line operational byline."""
    normalized = " ".join(focus.split())
    if len(normalized) < FOCUS_MIN_LENGTH:
        raise StateError(
            f"focus must be at least {FOCUS_MIN_LENGTH} characters and describe "
            "current work plus a next checkpoint or blocker"
        )
    if len(normalized) > FOCUS_MAX_LENGTH:
        raise StateError(
            f"focus must be at most {FOCUS_MAX_LENGTH} characters; put detailed "
            "handoffs in the project wiki or a message"
        )
    return normalized


def focus_preview(focus: str, limit: int = FOCUS_DISPLAY_LENGTH) -> str:
    """Return the shared compact representation used by agent-list surfaces."""
    normalized = " ".join(focus.split())
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 1].rstrip() + "…"


def session_focus_preview(session: Session) -> str:
    """Render legacy blank or terse focus without pretending it is informative."""
    focus = " ".join(session.status.split())
    if not focus:
        focus = default_focus(session.name, session.harness)
    elif len(focus) < FOCUS_MIN_LENGTH:
        focus = FOCUS_NEEDS_DETAIL
    return focus_preview(focus)


class StateStore:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or state_home()
        self.path = self.root / "sessions.json"

    @property
    def history_path(self) -> Path:
        return self.root / "session-history.jsonl"

    def _ensure_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        # mkdir's `mode` is ignored if the dir already exists; chmod explicitly
        # so state created under a permissive umask gets tightened on next op.
        os.chmod(self.root, 0o700)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Serialize concurrent state mutations across processes.

        Uses a separate lock file (rather than locking sessions.json directly)
        because `save()` atomically replaces the data file via rename, which
        would drop any lock held on the old inode.
        """
        self._ensure_root()
        lock_path = self.root / ".state.lock"
        # Open with O_CLOEXEC to avoid leaking the fd into spawned tmux
        # sessions. Mode 0o600 since the file just holds the lock.
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"next_number": 1, "sessions": []}
        try:
            data = json.loads(self.path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise StateError(f"cannot read state file {self.path}: {exc}") from exc
        data.setdefault("next_number", 1)
        data.setdefault("sessions", [])
        return data

    def save(self, data: dict[str, Any]) -> None:
        self._ensure_root()
        tmp = self.path.with_suffix(".json.tmp")
        # Create with 0o600 before writing so the file is never visible to
        # other users even briefly. write_text on an existing file preserves
        # the existing mode, so the chmod on the touched file is enough.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def snapshot_path(self, name: str = "last") -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
        return self.root / "snapshots" / f"{safe}.json"

    def has_snapshot(self, name: str = "last") -> bool:
        return self.snapshot_path(name).exists()

    def save_snapshot(self, name: str = "last") -> Path:
        path = self.snapshot_path(name)
        with self._locked():
            path.parent.mkdir(parents=True, exist_ok=True)
            data = self.load()
            data["snapshot_name"] = name
            data["snapshot_created_at"] = utc_now()
            tmp = path.with_suffix(".json.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
            os.chmod(tmp, 0o600)
            tmp.replace(path)
        return path

    def load_snapshot(self, name: str = "last") -> list[Session]:
        path = self.snapshot_path(name)
        if not path.exists():
            raise NotFound(f"no Hero Code snapshot found for {name!r}")
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise StateError(f"cannot read snapshot {path}: {exc}") from exc
        return [Session.from_dict(item) for item in data.get("sessions", [])]

    def archive_snapshot(self, name: str = "last") -> Path | None:
        path = self.snapshot_path(name)
        if not path.exists():
            return None
        archive_dir = self.root / "snapshots" / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        archived = archive_dir / f"{path.stem}-{utc_filename_now()}.json"
        path.replace(archived)
        return archived

    def upsert(self, session: Session) -> Session:
        validate_name(session.name)
        with self._locked():
            data = self.load()
            sessions = [Session.from_dict(item) for item in data["sessions"]]
            for existing in sessions:
                if existing.name == session.name and existing.number != session.number:
                    raise DuplicateName(f"session named {session.name!r} already exists")
                if existing.number == session.number and existing.name != session.name:
                    raise StateError(f"session number {session.number} is already used")
            replaced = False
            next_sessions = []
            for existing in sessions:
                if existing.number == session.number:
                    next_sessions.append(session)
                    replaced = True
                else:
                    next_sessions.append(existing)
            if not replaced:
                next_sessions.append(session)
            data["sessions"] = [item.to_dict() for item in next_sessions]
            data["next_number"] = max(
                int(data["next_number"]),
                max((item.number for item in next_sessions), default=0) + 1,
            )
            self.save(data)
        return session

    def all(self) -> list[Session]:
        return [Session.from_dict(item) for item in self.load()["sessions"]]

    def record_history(self, session: Session, event: str) -> None:
        """Append a successful lifecycle observation without mutating state.

        This is intentionally a small JSONL ledger rather than a second
        authoritative session store. It makes past workspace ownership
        discoverable after cleanup, while retained snapshots provide useful
        best-effort history for sessions created before this feature existed.
        """
        if event not in {"started", "stopped"}:
            raise StateError(f"invalid session-history event {event!r}")
        record = {"at": utc_now(), "event": event, "session": session.to_dict()}
        with self._locked():
            fd = os.open(
                self.history_path,
                os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC,
                0o600,
            )
            try:
                with os.fdopen(fd, "a") as handle:
                    handle.write(json.dumps(record, sort_keys=True) + "\n")
            finally:
                # fdopen closes normally; keep this defensive for an error
                # raised before ownership transfers to the context manager.
                try:
                    os.chmod(self.history_path, 0o600)
                except OSError:
                    pass

    def history_for_directory(self, directory: Path) -> list[HistoricalSession]:
        """Return all HC sessions ever observed for one exact workspace path."""
        target = str(directory.expanduser().resolve())
        observations: dict[tuple[str, Harness, str], list[str]] = {}

        def observe(session: Session, at: str) -> None:
            if session.name == HOME_SESSION_NAME or session.directory != target:
                return
            key = (session.name, session.harness, session.directory)
            observations.setdefault(key, []).append(at or session.updated_at or session.created_at)

        if self.history_path.exists():
            try:
                with self.history_path.open(errors="replace") as handle:
                    for line in handle:
                        try:
                            record = json.loads(line)
                            session = Session.from_dict(record["session"])
                        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                            continue
                        observe(session, str(record.get("at", "")))
            except OSError:
                pass

        snapshots_dir = self.root / "snapshots"
        snapshot_paths = list(snapshots_dir.glob("*.json"))
        archive_dir = snapshots_dir / "archive"
        if archive_dir.is_dir():
            snapshot_paths.extend(archive_dir.glob("*.json"))
        for path in snapshot_paths:
            try:
                data = json.loads(path.read_text())
                at = str(data.get("snapshot_created_at") or "")
                for item in data.get("sessions", []):
                    observe(Session.from_dict(item), at)
            except (OSError, TypeError, ValueError, json.JSONDecodeError):
                continue

        active = {
            (session.name, session.harness, session.directory)
            for session in self.all()
            if session.name != HOME_SESSION_NAME and session.directory == target
        }
        for session in self.all():
            if session.name != HOME_SESSION_NAME and session.directory == target:
                observe(session, session.updated_at or session.created_at)

        history = []
        for (name, harness, session_directory), timestamps in observations.items():
            meaningful = sorted(timestamp for timestamp in timestamps if timestamp)
            first = meaningful[0] if meaningful else "unknown"
            last = meaningful[-1] if meaningful else "unknown"
            history.append(
                HistoricalSession(
                    name=name,
                    harness=harness,
                    directory=session_directory,
                    first_seen=first,
                    last_seen=last,
                    observations=len(timestamps),
                    active_now=(name, harness, session_directory) in active,
                )
            )
        return sorted(history, key=lambda item: (item.last_seen, item.name), reverse=True)

    def resolve(self, ident: str | int) -> Session:
        ident_s = str(ident)
        matches = [
            session
            for session in self.all()
            if str(session.number) == ident_s or session.name == ident_s
        ]
        if not matches:
            raise NotFound(f"no Hero Code session found for {ident_s!r}")
        if len(matches) > 1:
            raise StateError(f"ambiguous session identifier {ident_s!r}")
        return matches[0]

    def get_optional(self, ident: str | int) -> Session | None:
        try:
            return self.resolve(ident)
        except NotFound:
            return None

    def create(
        self,
        name: str,
        harness: Harness,
        directory: Path,
        local_model: str | None = None,
        local_agent: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        parent_session: str | None = None,
        family_id: str | None = None,
        ephemeral: bool = False,
        family: bool = False,
        yolo: bool = False,
    ) -> Session:
        validate_name(name)
        if ephemeral and not family:
            raise StateError("ephemeral sessions require family=True")
        if parent_session:
            validate_name(parent_session)
        with self._locked():
            data = self.load()
            sessions = [Session.from_dict(item) for item in data["sessions"]]
            if any(session.name == name for session in sessions):
                raise DuplicateName(f"session named {name!r} already exists")
            parent = next(
                (session for session in sessions if session.name == parent_session),
                None,
            )
            resolved_family_id = (
                (
                    family_id
                    or (parent.family_id if parent else "")
                    or family_id_for_directory(directory)
                )
                if family
                else ""
            )
            if name == HOME_SESSION_NAME:
                if harness != "shell":
                    raise StateError("the reserved home session must use the shell harness")
                occupant = next(
                    (item for item in sessions if item.number == HOME_SESSION_NUMBER),
                    None,
                )
                if occupant is not None:
                    raise StateError(
                        f"session number 1 is occupied by {occupant.name!r}; "
                        "clean up stale state before creating home"
                    )
                number = HOME_SESSION_NUMBER
            else:
                number = next_available_number(sessions)
            now = utc_now()
            session = Session(
                number=number,
                name=name,
                harness=harness,
                directory=str(directory.resolve()),
                tmux_session=f"hc_{number}_{name}",
                status=default_focus(name, harness),
                created_at=now,
                updated_at=now,
                local_model=local_model,
                local_agent=local_agent,
                provider=provider,
                model=model,
                family_id=resolved_family_id,
                parent_session=(parent_session or "") if family else "",
                ephemeral=ephemeral,
                yolo=yolo,
                # Claude and Pi support caller-assigned conversation IDs.
                # Assigning one at creation makes snapshot restore exact and
                # avoids their workspace-global "continue last" behavior.
                #
                # prime-agent has no --session-id, but `--resume <path>` accepts
                # a path that does not exist yet and starts a fresh session
                # there, so HC dictates the transcript path instead of
                # discovering it. That also avoids `-c/--continue`, whose
                # newest-mtime-in-cwd selector is ambiguous between siblings.
                resume_id=(
                    str(uuid.uuid4())
                    if harness in {"claude", "pi"}
                    else prime_agent_session_path(number, name)
                    if harness == "prime_agent"
                    else ""
                ),
            )
            data["next_number"] = max(int(data["next_number"]), number + 1)
            data["sessions"].append(session.to_dict())
            self.save(data)
        return session

    def update_status(self, ident: str | int, status: str) -> Session:
        normalized_status = normalize_focus(status)
        with self._locked():
            data = self.load()
            sessions = [Session.from_dict(item) for item in data["sessions"]]
            target = self.resolve(ident)
            updated = replace(target, status=normalized_status, updated_at=utc_now())
            data["sessions"] = [
                (updated if session.number == target.number else session).to_dict()
                for session in sessions
            ]
            self.save(data)
        return updated

    def rename(self, ident: str | int, new_name: str) -> tuple[Session, Session]:
        validate_name(new_name)
        with self._locked():
            data = self.load()
            sessions = [Session.from_dict(item) for item in data["sessions"]]
            target = self.resolve(ident)
            if any(
                session.name == new_name and session.number != target.number
                for session in sessions
            ):
                raise DuplicateName(f"session named {new_name!r} already exists")
            updated = replace(
                target,
                name=new_name,
                tmux_session=f"hc_{target.number}_{new_name}",
                updated_at=utc_now(),
            )
            data["sessions"] = [
                (updated if session.number == target.number else session).to_dict()
                for session in sessions
            ]
            self.save(data)
        return target, updated

    def delete(self, ident: str | int) -> Session:
        with self._locked():
            target = self.resolve(ident)
            data = self.load()
            sessions = [Session.from_dict(item) for item in data["sessions"]]
            data["sessions"] = [
                session.to_dict() for session in sessions if session.number != target.number
            ]
            self.save(data)
        return target

    def clear(self) -> list[Session]:
        with self._locked():
            data = self.load()
            sessions = [Session.from_dict(item) for item in data["sessions"]]
            data["sessions"] = []
            self.save(data)
        return sessions

    def prune(self, keep: Callable[[Session], bool]) -> list[Session]:
        with self._locked():
            data = self.load()
            sessions = [Session.from_dict(item) for item in data["sessions"]]
            kept = []
            removed = []
            for session in sessions:
                if keep(session):
                    kept.append(session)
                else:
                    removed.append(session)
            if removed:
                data["sessions"] = [session.to_dict() for session in kept]
                self.save(data)
        return removed


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_filename_now() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def family_id_for_directory(directory: Path) -> str:
    """Stable family key for a project/worktree path.

    The wiki's storage plan keys family state by absolute-path hash under
    ~/.local/state/hero_code/families/. Persist the same key on sessions so
    MCP consumers can group agents before richer family files exist.
    """
    digest = hashlib.sha256(str(directory.resolve()).encode("utf-8")).hexdigest()
    return digest[:16]


def validate_name(name: str) -> None:
    if not NAME_RE.fullmatch(name):
        raise StateError(
            "session names must start with a letter and contain only letters, "
            "numbers, underscores, and hyphens"
        )


def next_available_number(sessions: list[Session]) -> int:
    used = {session.number for session in sessions}
    # #1 is permanently reserved for the mobile bridge's persistent home
    # shell, even when that shell has not been materialized yet.
    number = HOME_SESSION_NUMBER + 1
    while number in used:
        number += 1
    return number
