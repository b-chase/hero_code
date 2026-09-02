"""Lifecycle hooks for hc agents, intended to be wired into harness hook configs.

Each function in this module corresponds to a harness lifecycle event (e.g.
SessionStart, UserPromptSubmit). They are invoked via small entry-point
shims (e.g. `hc-hook-session-start`) that emit text to stdout; the harness
captures that output and injects it into the agent's context.

Design rules:
- A hook MUST be a no-op (silent, exit 0) when HC_AGENT_NAME is missing.
  The same shim is wired into a user's global harness config, so it fires
  for non-hc sessions too — emitting context-pollution in that case would
  be a regression.
- A hook MUST never block the harness on a network call or slow I/O.
  Everything reads local filesystem or process env only.
- A hook's stdout is the context payload. stderr is for debugging and
  the harness ignores it; non-zero exit codes are tolerated.
- A hook MUST keep its output short. SessionStart fires before every turn;
  long output bloats every system prompt for the rest of the session.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import identity
from .config import state_home


_AUTO_PROFILE_CHARS = 1000
_AUTO_CAPSULE_CHARS = 1400
_AUTO_RAW_SNAPSHOT_CHARS = 6000


def _agent_env() -> dict[str, str] | None:
    name = os.environ.get("HC_AGENT_NAME")
    if not name:
        return None
    return {
        "name": name,
        "number": os.environ.get("HC_AGENT_NUMBER", "?"),
        "harness": os.environ.get("HC_AGENT_HARNESS", "?"),
        "directory": os.environ.get("HC_AGENT_DIRECTORY", "?"),
        "tmux_session": os.environ.get("HC_TMUX_SESSION", "?"),
        "family_id": os.environ.get("HC_AGENT_FAMILY_ID", ""),
        "parent_session": os.environ.get("HC_AGENT_PARENT_SESSION", ""),
        "ephemeral": os.environ.get("HC_AGENT_EPHEMERAL", "0"),
        "resume_id": os.environ.get("HC_AGENT_RESUME_ID", ""),
    }


def _mcp_tool(server: str, tool: str, harness: str) -> str:
    """Return the MCP spelling exposed by a harness for an HC tool."""
    if harness in {"gemini", "antigravity"}:
        return f"mcp_{server}_{tool}"
    if harness == "opencode":
        return f"{server}_{tool}"
    return f"mcp__{server}__{tool}"


def session_start_context(hook_input: dict[str, Any] | None = None) -> str:
    """Build the HC SessionStart identity prelude + unread-convo badge.

    Emits a short markdown block at session start so the agent knows
    immediately who it is, where it is, and whether it has pending convo
    traffic — without having to call whoami() or convo_inbox() on its
    first turn.

    Silent + exit 0 when called outside an hc session.
    """
    agent = _agent_env()
    if agent is None:
        return ""
    if hook_input is None:
        hook_input = _read_hook_input()
    hc_tool = lambda tool: _mcp_tool("hc", tool, agent["harness"])

    badge = _inbox_badge(agent["name"], agent["harness"])
    parts = [
        f"You are hc agent **{agent['name']}** "
        f"(session #{agent['number']}, harness `{agent['harness']}`)."
    ]
    parts.append(f"Working directory: `{agent['directory']}`.")
    parts.append(
        f"Keep your HC focus current with `{hc_tool('update_hc_focus')}`: "
        "`State: concrete work → next checkpoint or blocker` (24–160 characters). "
        "Put detailed handoffs in the project wiki or a message."
    )
    parts.append(
        "HC identity memory is global to your agent name. Use "
        f"`{hc_tool('identity_remember')}` only for durable corrections, role "
        f"constraints, or stable preferences, and `{hc_tool('identity_checkpoint')}` "
        "only at an accepted decision, major checkpoint, or handoff. Never "
        "write routine progress, acknowledgments, focus text, or wiki duplicates."
    )
    if agent["family_id"]:
        agent_class = "ephemeral" if agent["ephemeral"] == "1" else "resident"
        lineage = f"Family `{agent['family_id']}`; class `{agent_class}`"
        if agent["parent_session"]:
            lineage += f"; parent `{agent['parent_session']}`"
        lineage += "."
        parts.append(lineage)
    spawner = os.environ.get("HC_SPAWNER_NAME", "")
    if spawner:
        parts.append(
            f"You were spawned by hc agent **{spawner}**. If a brief tells "
            f"you to ping/handoff to \"the originating session\" without "
            f"naming, use `{spawner}` (or call `{hc_tool('whoami')}` to read "
            f"`spawned_by` directly) — never trust hardcoded names that may "
            f"be stale from prior conventions."
        )
    if badge:
        parts.append(badge)

    try:
        memory = identity.context(
            agent["name"],
            current_session_id=str(
                hook_input.get("session_id")
                or hook_input.get("sessionId")
                or agent["resume_id"]
            ),
            current_harness=agent["harness"],
        )
    except (identity.IdentityError, OSError) as exc:
        print(f"hc SessionStart memory unavailable: {exc}", file=sys.stderr)
        memory = identity.IdentityContext(agent["name"], {}, None, None)
    if memory.profile:
        ordered = sorted(
            memory.profile.items(),
            key=lambda item: (item[0] not in {"role", "team"}, item[0]),
        )
        facts, omitted = _bounded_entries(
            [f"{key}: {value}" for key, value in ordered],
            _AUTO_PROFILE_CHARS,
        )
        profile_text = "Durable identity facts (fallible): " + "; ".join(facts)
        if omitted:
            profile_text += (
                f" ({omitted} more fact{'s' if omitted != 1 else ''} available "
                f"through `{hc_tool('identity_context')}`.)"
            )
        parts.append(profile_text)
    if memory.capsule:
        capsule = memory.capsule
        capsule_lines = [f"Current continuity capsule (fallible): {capsule['objective']}"]
        if capsule["decisions"]:
            capsule_lines.append("Decisions: " + "; ".join(capsule["decisions"]))
        if capsule["next"]:
            capsule_lines.append("Next: " + capsule["next"])
        if capsule["blocker"]:
            capsule_lines.append("Blocker: " + capsule["blocker"])
        capsule_text = "\n".join(capsule_lines)
        parts.append(_truncate_context(capsule_text, _AUTO_CAPSULE_CHARS))

    source = str(
        hook_input.get("source")
        or hook_input.get("trigger")
        or hook_input.get("matcher")
        or ""
    ).lower()
    if memory.raw_snapshot and source != "compact":
        snapshot = memory.raw_snapshot
        parts.append(
            "Raw prior-compaction snapshot (fallible; continuity gap detected):\n"
            + _truncate_context(
                str(snapshot.get("summary", "")),
                _AUTO_RAW_SNAPSHOT_CHARS,
                suffix=(
                    "\n[…automatic recovery excerpt truncated; call "
                    f"`{hc_tool('identity_context')}` only if the missing detail "
                    "is necessary.]"
                ),
            )
        )
    if memory.profile or memory.capsule or memory.raw_snapshot:
        parts.append(
            "Stored identity memory is advisory. Current user instructions, "
            "repository policy, and observed state override it."
        )

    return "\n".join(parts)


def _bounded_entries(entries: list[str], max_chars: int) -> tuple[list[str], int]:
    shown: list[str] = []
    used = 0
    for entry in entries:
        extra = len(entry) + (2 if shown else 0)
        if shown and used + extra > max_chars:
            break
        shown.append(entry)
        used += extra
    return shown, len(entries) - len(shown)


def _truncate_context(
    text: str,
    max_chars: int,
    *,
    suffix: str = "\n[…truncated]",
) -> str:
    if len(text) <= max_chars:
        return text
    keep = max(0, max_chars - len(suffix))
    return text[:keep].rstrip() + suffix


def session_start_main() -> int:
    """Emit the native Claude/Codex SessionStart text payload."""
    context = session_start_context()
    if context:
        print(context)
    return 0


def post_compact_main() -> int:
    """PostCompact hook: retain the harness's raw summary for recovery.

    This never overwrites the agent-curated capsule. Missing agent identity or
    compact summary is an intentional silent no-op.
    """
    agent = _agent_env()
    if agent is None:
        return 0
    hook_input = _read_hook_input()
    compact_summary = str(
        hook_input.get("compact_summary")
        or hook_input.get("compactSummary")
        or ""
    )
    if not compact_summary.strip():
        return 0
    try:
        identity.save_raw_snapshot(
            agent["name"],
            compact_summary=compact_summary,
            session_id=str(
                hook_input.get("session_id")
                or hook_input.get("sessionId")
                or agent["resume_id"]
            ),
            harness=agent["harness"],
            cwd=agent["directory"],
            trigger=str(
                hook_input.get("trigger")
                or hook_input.get("source")
                or "compact"
            ),
        )
    except (identity.IdentityError, OSError) as exc:
        print(f"hc PostCompact snapshot unavailable: {exc}", file=sys.stderr)
    return 0


def _gemini_hook_output(context: str = "") -> None:
    """Emit the JSON protocol Gemini requires from hook commands."""
    payload: dict[str, Any] = {"suppressOutput": True}
    if context:
        payload["hookSpecificOutput"] = {"additionalContext": context}
    print(json.dumps(payload))


def gemini_session_start_main() -> int:
    """Gemini SessionStart adapter: inject HC and wiki context as JSON."""
    hook_input = _read_hook_input()
    context = session_start_context(hook_input)
    if context:
        cwd_value = hook_input.get("cwd")
        cwd = Path(str(cwd_value)) if cwd_value else Path.cwd()
        wiki = project_wiki_context(cwd, harness="gemini")
        if wiki:
            context = f"{context}\n\n{wiki}"
    _gemini_hook_output(context)
    return 0


_GEMINI_RECOVERY_MAX_MESSAGES = 16
_GEMINI_RECOVERY_MAX_CHARS = 12 * 1024


def _gemini_home() -> Path:
    return Path(os.environ.get("GEMINI_CLI_HOME", Path.home() / ".gemini"))


def _gemini_visible_text(record: dict[str, Any]) -> tuple[str, str] | None:
    """Extract only user/model visible text; reject thoughts and tool data."""
    role = str(record.get("role") or record.get("type") or "").lower()
    if role == "gemini":
        role = "model"
    if role not in {"user", "model", "assistant"}:
        return None
    content = record.get("content")
    if isinstance(content, str):
        return ("User" if role == "user" else "Model", content)
    if not isinstance(content, list):
        return None
    text: list[str] = []
    for part in content:
        if not isinstance(part, dict) or part.get("thought"):
            continue
        value = part.get("text")
        if isinstance(value, str):
            text.append(value)
    if not text:
        return None
    return ("User" if role == "user" else "Model", "\n".join(text))


def _gemini_recovery_extract(transcript_path: str) -> str:
    """Return a small, visible-text-only recovery extract from Gemini JSONL."""
    path = Path(transcript_path).expanduser()
    try:
        resolved = path.resolve(strict=True)
        permitted = (_gemini_home() / "tmp").resolve()
        if not resolved.is_relative_to(permitted) or not resolved.is_file():
            return ""
        # Hooks receive an agent-owned transcript location, but retain a hard
        # cap so a malformed file never adds material synchronous I/O.
        if resolved.stat().st_size > 4 * 1024 * 1024:
            return ""
        messages: list[tuple[str, str]] = []
        with resolved.open(errors="replace") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    visible = _gemini_visible_text(record)
                    if visible:
                        messages.append(visible)
    except OSError:
        return ""
    if not messages:
        return ""
    preamble = (
        "Gemini pre-compression recovery extract (visible user/model text only; "
        "not a generated summary):\n"
    )
    chunks: list[str] = []
    remaining = _GEMINI_RECOVERY_MAX_CHARS - len(preamble)
    for role, text in reversed(messages[-_GEMINI_RECOVERY_MAX_MESSAGES:]):
        chunk = f"{role}: {text.strip()}"
        if not chunk.strip() or remaining <= 0:
            continue
        if len(chunk) > remaining:
            chunk = chunk[-remaining:]
        chunks.append(chunk)
        remaining -= len(chunk) + 2
    if not chunks:
        return ""
    return preamble + "\n\n".join(reversed(chunks))


def gemini_precompress_main() -> int:
    """Save a bounded Gemini continuity extract before transcript compaction."""
    agent = _agent_env()
    hook_input = _read_hook_input()
    if agent is None:
        _gemini_hook_output()
        return 0
    extract = _gemini_recovery_extract(str(hook_input.get("transcript_path") or ""))
    if extract:
        try:
            identity.save_raw_snapshot(
                agent["name"],
                compact_summary=extract,
                session_id=str(hook_input.get("session_id") or agent["resume_id"]),
                harness="gemini",
                cwd=str(hook_input.get("cwd") or agent["directory"]),
                trigger=str(hook_input.get("trigger") or "pre-compress"),
            )
        except (identity.IdentityError, OSError) as exc:
            print(f"hc Gemini PreCompress snapshot unavailable: {exc}", file=sys.stderr)
    _gemini_hook_output()
    return 0


def antigravity_pre_invocation_main() -> int:
    """Inject HC identity once at the beginning of an Antigravity run."""
    hook_input = _read_hook_input()
    conversation_id = str(hook_input.get("conversationId") or "unknown")
    _bind_antigravity_conversation(conversation_id)
    if not _antigravity_should_inject(conversation_id):
        print("{}")
        return 0
    context = session_start_context(
        {"session_id": hook_input.get("conversationId", ""), "source": "startup"}
    )
    if context:
        workspaces = hook_input.get("workspacePaths") or []
        if isinstance(workspaces, list) and workspaces:
            wiki = project_wiki_context(Path(str(workspaces[0])), harness="antigravity")
            if wiki:
                context = f"{context}\n\n{wiki}"
        print(json.dumps({"injectSteps": [{"ephemeralMessage": context}]}))
    else:
        print("{}")
    return 0


def opencode_hook_main() -> int:
    """OpenCode plugin adapter for identity context and exact session binding."""
    hook_input = _read_hook_input()
    action = str(hook_input.get("action") or "context")
    agent = _agent_env()
    if agent is None or agent["harness"] != "opencode":
        print("{}")
        return 0
    session_id = str(hook_input.get("session_id") or "")
    if session_id.startswith("ses_"):
        try:
            from .resume import bind_opencode_session
            from .state import StateStore

            provider = os.environ.get("HC_AGENT_PROVIDER", "")
            model = os.environ.get("HC_AGENT_MODEL", "")
            bind_opencode_session(
                session_id, agent["name"], agent["directory"], provider, model
            )
            store = StateStore()
            session = store.resolve(agent["name"])
            if (
                session.harness == "opencode"
                and Path(session.directory).resolve()
                == Path(agent["directory"]).resolve()
                and session.resume_id != session_id
            ):
                store.upsert(replace(session, resume_id=session_id))
        except Exception as exc:
            print(f"hc OpenCode session binding unavailable: {exc}", file=sys.stderr)
    if action == "bind":
        print("{}")
        return 0
    context = session_start_context(
        {"session_id": session_id, "source": hook_input.get("source", "startup")}
    )
    cwd = Path(str(hook_input.get("directory") or agent["directory"]))
    wiki = project_wiki_context(cwd, harness="opencode")
    if wiki:
        context = f"{context}\n\n{wiki}" if context else wiki
    print(json.dumps({"context": context}))
    return 0


def _bind_antigravity_conversation(conversation_id: str) -> None:
    """Persist Antigravity's server-assigned UUID into the owning HC record."""
    try:
        uuid.UUID(conversation_id)
    except ValueError:
        return
    agent = _agent_env()
    if agent is None:
        return
    try:
        from .state import StateStore

        store = StateStore()
        session = store.resolve(agent["name"])
        if session.harness != "antigravity":
            return
        if Path(session.directory).resolve() != Path(agent["directory"]).resolve():
            return
        if session.resume_id != conversation_id:
            store.upsert(replace(session, resume_id=conversation_id))
    except Exception as exc:
        # Hook context is still useful if state is temporarily unavailable.
        print(f"hc Antigravity conversation binding unavailable: {exc}", file=sys.stderr)


def _antigravity_should_inject(conversation_id: str) -> bool:
    """Inject once per Antigravity process and conversation.

    Antigravity can perform internal model invocations before workspace hooks,
    so its numeric ``invocationNum`` is not a reliable SessionStart signal.
    The hook shim is exec'd by a stable CLI parent process; pairing that PID
    with the conversation UUID gives us startup/resume semantics without
    repeating the context on every agent loop.
    """
    safe_id = "".join(
        character if character.isalnum() or character in "-_" else "_"
        for character in conversation_id
    )[:128]
    marker_dir = state_home() / "hook-state" / "antigravity"
    marker = marker_dir / f"{safe_id or 'unknown'}.json"
    parent_pid = os.getppid()
    try:
        if marker.exists():
            value = json.loads(marker.read_text())
            if int(value.get("parent_pid", -1)) == parent_pid:
                return False
        marker_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(marker_dir, 0o700)
        marker.write_text(json.dumps({"parent_pid": parent_pid}) + "\n")
        os.chmod(marker, 0o600)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        # Prefer a duplicate advisory injection over silently losing identity.
        print(f"hc Antigravity hook marker unavailable: {exc}", file=sys.stderr)
    return True


def _read_hook_input() -> dict:
    try:
        raw = sys.stdin.read()
    except (OSError, RuntimeError):
        return {}
    if not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def project_wiki_main() -> int:
    """SessionStart hook: surface the current project's wiki README.

    The harnesswiki convention is `~/projects/<project>/wiki/README.md`.
    This hook walks up from cwd to find the enclosing project, then emits
    the Purpose + Current Priorities sections so the agent has substantive
    context about *this codebase* on its first turn — without needing to
    remember to call `mcp__harnesswiki__wiki_for_project`.

    Silent + exit 0 when no wiki is found.
    """
    context = project_wiki_context()
    if context:
        print(context)
    return 0


def project_wiki_context(cwd: Path | None = None, harness: str = "") -> str:
    """Build project-wiki context without choosing a hook protocol."""
    cwd = cwd or Path.cwd()
    readme = _find_project_wiki_readme(cwd)
    if readme is None:
        return ""
    body = _summarize_wiki_readme(readme)
    if not body:
        return ""
    project = _project_name_for(readme)
    tool = _mcp_tool("harnesswiki", "wiki_for_project", harness)
    return (
        f"📚 Wiki context for `{project}` (from `{readme}`):\n\n{body}"
        f"\n(Full README via `{tool} project=\"{project}\"`.)"
    )


def _find_project_wiki_readme(start: Path) -> Path | None:
    """Walk up from `start` until we find `<project>/wiki/README.md`."""
    home = Path.home()
    cur = start.resolve()
    while cur != cur.parent and cur != home and home in cur.parents:
        candidate = cur / "wiki" / "README.md"
        if candidate.is_file():
            return candidate
        cur = cur.parent
    return None


def _project_name_for(readme: Path) -> str:
    # readme is `.../projects/<name>/wiki/README.md`; the project name is two
    # levels up from the readme.
    return readme.parent.parent.name


# Markdown headers we extract from the README, in order of importance. Other
# sections (Risks, Open follow-ups, Cross-Project Notes, etc.) stay reachable
# via the explicit MCP call but don't bloat every session prompt.
_WIKI_SECTIONS_TO_SURFACE = ("Purpose", "Current Priorities")
_WIKI_MAX_LINES = 40


def _summarize_wiki_readme(readme: Path) -> str:
    try:
        text = readme.read_text()
    except OSError:
        return ""
    sections = _split_markdown_sections(text)
    out_lines: list[str] = []
    for header in _WIKI_SECTIONS_TO_SURFACE:
        body = sections.get(header)
        if not body:
            continue
        out_lines.append(f"## {header}")
        out_lines.append(body.rstrip())
        out_lines.append("")
    if not out_lines:
        return ""
    truncated = out_lines[: _WIKI_MAX_LINES]
    if len(out_lines) > _WIKI_MAX_LINES:
        truncated.append(f"… ({len(out_lines) - _WIKI_MAX_LINES} more lines)")
    return "\n".join(truncated).rstrip() + "\n"


def _split_markdown_sections(text: str) -> dict[str, str]:
    """Return {header_title: body} for every `## Header` block."""
    sections: dict[str, str] = {}
    current_header: str | None = None
    current_body: list[str] = []
    for line in text.splitlines():
        if line.startswith("## ") and not line.startswith("### "):
            if current_header is not None:
                sections[current_header] = "\n".join(current_body).strip()
            current_header = line[3:].strip()
            current_body = []
        elif current_header is not None:
            current_body.append(line)
    if current_header is not None:
        sections[current_header] = "\n".join(current_body).strip()
    return sections


def _inbox_badge(name: str, harness: str = "") -> str:
    """Return a one-line `N unread convo` notice, or empty string."""
    try:
        from . import convos
    except ImportError:
        return ""
    try:
        summaries = convos.list_convos_for(name)
    except Exception:
        return ""
    total_unread = sum(s.unread_count for s in summaries)
    if total_unread <= 0:
        return ""
    peers = [s.peer for s in summaries if s.unread_count > 0]
    peer_list = ", ".join(sorted(peers))
    return (
        f"📨 You have **{total_unread}** unread convo message(s) "
        f"from: {peer_list}. Read with `{_mcp_tool('hc', 'convo_inbox', harness)}` / "
        f"`{_mcp_tool('hc', 'convo_read', harness)} with_agent=<peer>`."
    )
