"""Resolve persisted harness conversations to Hero Code sessions.

Codex's ``resume --last`` is scoped only by cwd.  That is not enough for HC:
several named agents commonly share a workspace, and the newest one may still
be running.  Codex records the HC SessionStart marker in each rollout, so we
use that marker to bind a rollout UUID to the HC name/number that created it.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path

from .config import state_home
from .models import Session


_HC_MARKER = re.compile(
    r"You are hc agent \*\*([A-Za-z][A-Za-z0-9_-]*)\*\* "
    r"\(session #(\d+), harness `([a-z_]+)`\)\."
)


@dataclass(frozen=True)
class CodexRollout:
    session_id: str
    cwd: str
    mtime: float
    hc_name: str = ""
    hc_number: int = 0


@dataclass(frozen=True)
class ClaudeConversation:
    session_id: str
    cwd: str
    mtime: float
    hc_name: str


@dataclass(frozen=True)
class GeminiConversation:
    session_id: str
    cwd: str
    mtime: float
    hc_name: str = ""


@dataclass(frozen=True)
class AntigravityConversation:
    session_id: str
    cwd: str
    mtime: float
    hc_name: str = ""


@dataclass(frozen=True)
class OpenCodeConversation:
    session_id: str
    cwd: str
    mtime: float
    hc_name: str = ""
    provider: str = ""
    model: str = ""


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))


def _gemini_home() -> Path:
    """Gemini CLI's config directory, respecting its documented override."""
    return Path(os.environ.get("GEMINI_CLI_HOME", Path.home() / ".gemini"))


def _antigravity_home() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli"


def _opencode_data_home() -> Path:
    return Path(
        os.environ.get(
            "OPENCODE_DATA_HOME", Path.home() / ".local" / "share" / "opencode"
        )
    )


def opencode_binding_dir() -> Path:
    return state_home() / "opencode_sessions"


# The session id is interpolated straight into a filename below, so this is a
# path-containment control as much as a format check. A bare
# ``startswith("ses_")`` is not sufficient: "ses_../../../../tmp/x" satisfies it
# and escapes the binding directory. Anchor both ends and permit only
# characters that cannot traverse.
_OPENCODE_SESSION_RE = re.compile(r"^ses_[A-Za-z0-9_-]+$")


def bind_opencode_session(
    session_id: str,
    hc_name: str,
    cwd: str,
    provider: str = "",
    model: str = "",
) -> Path:
    """Persist an HC↔OpenCode binding independently of live session state."""
    if not _OPENCODE_SESSION_RE.match(session_id):
        raise ValueError(
            f"invalid OpenCode session id {session_id!r}: expected ses_ "
            "followed by url-safe characters"
        )
    directory = opencode_binding_dir()
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    path = directory / f"{session_id}.json"
    payload = {
        "session_id": session_id,
        "hc_name": hc_name,
        "cwd": str(Path(cwd).resolve()),
        "provider": provider,
        "model": model,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return path


def opencode_conversations() -> list[OpenCodeConversation]:
    """Read HC bindings and validate them against OpenCode's canonical DB."""
    db_path = _opencode_data_home() / "opencode.db"
    db_rows: dict[str, tuple[str, float, str, str]] = {}
    if db_path.exists():
        try:
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as db:
                for session_id, directory, updated, model_json in db.execute(
                    'SELECT id, directory, time_updated, model FROM "session"'
                ):
                    provider = model = ""
                    try:
                        selected = json.loads(model_json or "{}")
                        provider = str(selected.get("providerID") or "")
                        model = str(selected.get("id") or "")
                    except (TypeError, json.JSONDecodeError):
                        pass
                    db_rows[str(session_id)] = (
                        str(Path(directory).resolve()),
                        float(updated or 0) / 1000.0,
                        provider,
                        model,
                    )
        except (OSError, sqlite3.Error):
            return []
    conversations: list[OpenCodeConversation] = []
    for path in opencode_binding_dir().glob("ses_*.json"):
        try:
            binding = json.loads(path.read_text())
            session_id = str(binding["session_id"])
            row = db_rows.get(session_id)
            if row is None:
                continue
            cwd, mtime, db_provider, db_model = row
            bound_cwd = str(Path(str(binding["cwd"])).resolve())
            if cwd != bound_cwd:
                continue
            conversations.append(
                OpenCodeConversation(
                    session_id=session_id,
                    cwd=cwd,
                    mtime=mtime or path.stat().st_mtime,
                    hc_name=str(binding["hc_name"]),
                    provider=str(binding.get("provider") or db_provider),
                    model=str(binding.get("model") or db_model),
                )
            )
        except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
            continue
    return sorted(conversations, key=lambda item: item.mtime, reverse=True)


def codex_rollouts() -> list[CodexRollout]:
    rollouts: list[CodexRollout] = []
    sessions_dir = _codex_home() / "sessions"
    if not sessions_dir.is_dir():
        return rollouts
    for path in sessions_dir.rglob("*.jsonl"):
        try:
            with path.open(errors="replace") as handle:
                first = json.loads(handle.readline())
                payload = first.get("payload", {})
                session_id = str(payload.get("session_id") or payload.get("id") or "")
                cwd = str(payload.get("cwd") or "")
                if not session_id or not cwd:
                    continue
                hc_name = ""
                hc_number = 0
                # SessionStart is emitted near the beginning. Avoid reading an
                # entire long-running transcript merely to find its binding.
                for _ in range(24):
                    line = handle.readline()
                    if not line:
                        break
                    match = _HC_MARKER.search(line)
                    if match and match.group(3) == "codex":
                        hc_name = match.group(1)
                        hc_number = int(match.group(2))
                        break
            rollouts.append(
                CodexRollout(
                    session_id,
                    str(Path(cwd).resolve()),
                    path.stat().st_mtime,
                    hc_name,
                    hc_number,
                )
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            # A partially-written rollout must not make `hc save` fail.
            continue
    return sorted(rollouts, key=lambda item: item.mtime, reverse=True)


def claude_conversations() -> list[ClaudeConversation]:
    conversations: list[ClaudeConversation] = []
    projects_dir = _claude_home() / "projects"
    if not projects_dir.is_dir():
        return conversations
    for path in projects_dir.rglob("*.jsonl"):
        session_id = ""
        cwd = ""
        hc_name = ""
        try:
            with path.open(errors="replace") as handle:
                # Claude writes custom-title/agent-name records first and cwd
                # on the first user/system records. This also covers legacy HC
                # sessions created before we assigned UUIDs at launch time.
                for _ in range(64):
                    line = handle.readline()
                    if not line:
                        break
                    record = json.loads(line)
                    session_id = str(record.get("sessionId") or session_id)
                    cwd = str(record.get("cwd") or cwd)
                    hc_name = str(
                        record.get("agentName")
                        or record.get("customTitle")
                        or hc_name
                    )
                    if session_id and cwd and hc_name:
                        break
            if session_id and cwd and hc_name:
                conversations.append(
                    ClaudeConversation(
                        session_id,
                        str(Path(cwd).resolve()),
                        path.stat().st_mtime,
                        hc_name,
                    )
                )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
    return sorted(conversations, key=lambda item: item.mtime, reverse=True)


def gemini_conversations() -> list[GeminiConversation]:
    """Find Gemini main transcripts scoped by their recorded project root.

    Gemini stores a project-root sidecar next to each project's chats rather
    than repeating cwd in every JSONL record.  We read the header plus a small
    prefix only: the SessionStart identity marker is sufficient to associate a
    conversation with its HC name, and avoids scanning long agent logs.
    """
    conversations: list[GeminiConversation] = []
    tmp_dir = _gemini_home() / "tmp"
    if not tmp_dir.is_dir():
        return conversations
    for path in tmp_dir.glob("*/chats/session-*.jsonl"):
        project_root = path.parent.parent / ".project_root"
        try:
            cwd = project_root.read_text().strip()
            if not cwd:
                continue
            with path.open(errors="replace") as handle:
                header = json.loads(handle.readline())
                session_id = str(header.get("sessionId") or "")
                if not session_id:
                    continue
                hc_name = ""
                for _ in range(64):
                    line = handle.readline()
                    if not line:
                        break
                    match = _HC_MARKER.search(line)
                    if match and match.group(3) == "gemini":
                        hc_name = match.group(1)
                        break
            conversations.append(
                GeminiConversation(
                    session_id,
                    str(Path(cwd).resolve()),
                    path.stat().st_mtime,
                    hc_name,
                )
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            # A partially-written or foreign Gemini transcript must not make
            # save/restore fail. It simply remains unbound.
            continue
    return sorted(conversations, key=lambda item: item.mtime, reverse=True)


def antigravity_conversations() -> list[AntigravityConversation]:
    """Discover HC-bound Antigravity CLI conversations from their transcripts."""
    conversations: list[AntigravityConversation] = []
    brain = _antigravity_home() / "brain"
    if not brain.is_dir():
        return conversations
    for path in brain.glob("*/.system_generated/logs/transcript.jsonl"):
        try:
            session_id = path.parents[2].name
            hc_name = ""
            cwd = ""
            with path.open(errors="replace") as handle:
                for _ in range(128):
                    line = handle.readline()
                    if not line:
                        break
                    match = _HC_MARKER.search(line)
                    if match and match.group(3) == "antigravity":
                        hc_name = match.group(1)
                        directory = re.search(r"Working directory: `([^`]+)`", line)
                        if directory:
                            cwd = directory.group(1)
                        break
            if hc_name and cwd:
                conversations.append(
                    AntigravityConversation(
                        session_id, str(Path(cwd).resolve()), path.stat().st_mtime, hc_name
                    )
                )
        except OSError:
            continue
    return sorted(conversations, key=lambda item: item.mtime, reverse=True)


def _exact_codex_resume_id(
    session: Session, rollouts: list[CodexRollout]
) -> str:
    directory = str(Path(session.directory).resolve())
    # HC numbers are recyclable and can change across cleanup/restore. Names
    # are globally unique in live HC state, so name + cwd is the durable key.
    # The list is newest-first, which also handles repeated legacy launches.
    for rollout in rollouts:
        if rollout.cwd == directory and rollout.hc_name == session.name:
            return rollout.session_id
    return ""


def _exact_claude_resume_id(
    session: Session, conversations: list[ClaudeConversation]
) -> str:
    directory = str(Path(session.directory).resolve())
    for conversation in conversations:
        if conversation.cwd == directory and conversation.hc_name == session.name:
            return conversation.session_id
    return ""


def _exact_gemini_resume_id(
    session: Session, conversations: list[GeminiConversation]
) -> str:
    directory = str(Path(session.directory).resolve())
    for conversation in conversations:
        if conversation.cwd == directory and conversation.hc_name == session.name:
            return conversation.session_id
    return ""


def _exact_antigravity_resume_id(
    session: Session, conversations: list[AntigravityConversation]
) -> str:
    directory = str(Path(session.directory).resolve())
    for conversation in conversations:
        if conversation.cwd == directory and conversation.hc_name == session.name:
            return conversation.session_id
    return ""


def _exact_opencode_resume_id(
    session: Session, conversations: list[OpenCodeConversation]
) -> str:
    directory = str(Path(session.directory).resolve())
    for conversation in conversations:
        if conversation.cwd == directory and conversation.hc_name == session.name:
            return conversation.session_id
    return ""


def exact_resume_id(session: Session) -> str:
    if session.resume_id:
        return session.resume_id
    if session.harness == "codex":
        return _exact_codex_resume_id(session, codex_rollouts())
    if session.harness == "claude":
        return _exact_claude_resume_id(session, claude_conversations())
    if session.harness == "gemini":
        return _exact_gemini_resume_id(session, gemini_conversations())
    if session.harness == "antigravity":
        return _exact_antigravity_resume_id(session, antigravity_conversations())
    if session.harness == "opencode":
        return _exact_opencode_resume_id(session, opencode_conversations())
    return ""


def bind_resume_ids(sessions: list[Session]) -> list[Session]:
    rollouts = codex_rollouts()
    conversations = claude_conversations()
    gemini = gemini_conversations()
    antigravity = antigravity_conversations()
    opencode = opencode_conversations()
    bound = []
    for session in sessions:
        resume_id = session.resume_id
        if not resume_id and session.harness == "codex":
            resume_id = _exact_codex_resume_id(session, rollouts)
        elif not resume_id and session.harness == "claude":
            resume_id = _exact_claude_resume_id(session, conversations)
        elif not resume_id and session.harness == "gemini":
            resume_id = _exact_gemini_resume_id(session, gemini)
        elif not resume_id and session.harness == "antigravity":
            resume_id = _exact_antigravity_resume_id(session, antigravity)
        elif not resume_id and session.harness == "opencode":
            resume_id = _exact_opencode_resume_id(session, opencode)
        bound.append(
            replace(session, resume_id=resume_id) if resume_id else session
        )
    return bound


def select_inactive_resume_id(session: Session, active: list[Session]) -> str:
    """Pick an exact inactive resume ID without falling back to "latest"."""
    if session.harness not in {"codex", "gemini", "antigravity", "opencode"}:
        return ""
    if session.harness == "gemini":
        conversations = gemini_conversations()
        bound = {item.resume_id for item in active if item.number != session.number and item.resume_id}
        directory = str(Path(session.directory).resolve())
        for conversation in conversations:
            if (
                conversation.cwd == directory
                and conversation.hc_name == session.name
                and conversation.session_id not in bound
            ):
                return conversation.session_id
        return ""
    if session.harness == "antigravity":
        conversations = antigravity_conversations()
        bound = {item.resume_id for item in active if item.number != session.number and item.resume_id}
        directory = str(Path(session.directory).resolve())
        for conversation in conversations:
            if conversation.cwd == directory and conversation.hc_name == session.name and conversation.session_id not in bound:
                return conversation.session_id
        return ""
    if session.harness == "opencode":
        conversations = opencode_conversations()
        bound = {
            item.resume_id
            for item in active
            if item.number != session.number and item.resume_id
        }
        directory = str(Path(session.directory).resolve())
        for conversation in conversations:
            if (
                conversation.cwd == directory
                and conversation.hc_name == session.name
                and conversation.session_id not in bound
            ):
                return conversation.session_id
        return ""
    rollouts = codex_rollouts()
    bound = {
        resume_id
        for item in active
        if item.number != session.number
        for resume_id in [
            item.resume_id
            or (
                _exact_codex_resume_id(item, rollouts)
                if item.harness == "codex"
                else ""
            )
        ]
        if resume_id
    }
    directory = str(Path(session.directory).resolve())
    for rollout in rollouts:
        if rollout.cwd == directory and rollout.session_id not in bound:
            return rollout.session_id
    return ""
