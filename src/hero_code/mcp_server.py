"""hc-mcp: MCP server exposing hero_code's tmux session inventory and
the async file-backed conversation channel.

Two distinct messaging surfaces, each for a different use case:

- `message_hc_agent` / `handoff` — synchronous interrupt. Text is injected
  into the target agent's tmux pane via `tmux.send_text`. Useful when you
  want the receiving agent to see the message immediately as part of its
  primary view.
- `convo_*` — asynchronous file-backed conversation. Messages live as files
  in `~/.local/state/hero_code/convos/<pair>/messages/`; the `hc daemon`
  watches that tree and notifies recipients with an active directive.
  Budget-gated (default 10 messages) to prevent runaway loops.

Terminology note: the tool names below use "agent" to mean "a running
Hero Code session" — i.e. one tmux pane running a supported coding harness
(Codex, Claude Code, Gemini CLI, OpenCode, or a local lane).
This predates the `homunculi` project, whose "agent" (a homunculus) is
a persistent identity that may be instantiated as zero or more sessions.
A v2 rename to `list_hc_sessions` etc. is tracked but deferred to avoid
breaking existing MCP clients.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from .cli import create_agent
from .config import (
    DEFAULT_MCP_HTTP_HOST,
    DEFAULT_MCP_HTTP_PORT,
    load_config,
    state_home,
)
from .harness import resolve_local_target
from .state import StateStore, session_focus_preview
from . import convos, identity, resume as session_resume, skills, tmux
from . import team_client, team_mcp
from . import caller
from .caller import resolve_caller
from .team_client import FakeTeamClient
from .team_broker import BrokerClient


mcp = FastMCP("hc-mcp")


def _log_delivery(line: str) -> None:
    try:
        path = state_home() / "message_delivery.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        path.touch(mode=0o600, exist_ok=True)
        path.chmod(0o600)
        with path.open("a", encoding="utf-8") as h:
            h.write(f"[{convos.utc_now()}] {line}\n")
    except Exception:
        pass


def _require_hc_caller():
    """Return a caller that maps to a tracked HC session, or fail closed.

    User-level MCP entries are convenient for Codex and Claude, but those
    clients can also start outside HC. Empty ambient identity must never turn
    an ordinary session into an inventory, pane-read, or pane-write client.
    Optional identity fields are checked when present for compatibility with
    older stdio clients; current HC launches provide all of them.
    """
    value = resolve_caller()
    name = value.name.strip()
    if not name:
        raise RuntimeError(
            "hc-mcp session tools require an HC-launched agent; "
            "HC_AGENT_NAME is not set"
        )
    try:
        session = StateStore().resolve(name)
    except Exception as exc:
        raise RuntimeError(
            f"hc-mcp caller {name!r} is not a tracked HC session"
        ) from exc
    if value.number and value.number != str(session.number):
        raise RuntimeError(
            f"hc-mcp caller number {value.number!r} does not match tracked "
            f"session {session.number}"
        )
    if value.tmux_session and value.tmux_session != session.tmux_session:
        raise RuntimeError(
            "hc-mcp caller tmux identity does not match the tracked session"
        )
    return value


def _delivery_target(
    store: StateStore,
    *,
    tool: str,
    identifier: str | None,
    recipient: str | None,
    target_agent: str | None,
):
    """Resolve an MCP pane-delivery target without permitting ambiguity.

    ``identifier`` is the original public field, but its name is ambiguous to
    some MCP clients: Antigravity has interpreted it as the *calling* agent's
    identity after first trying the more natural ``recipient`` or
    ``target_agent`` fields.  Accept those explicit aliases, require every
    supplied alias to resolve to the same HC session, and reject self-delivery
    from an hc-spawned MCP process.  A malformed retry must never become a
    successful message injected into the sender's own composer.
    """
    supplied = [
        (field, value.strip())
        for field, value in (
            ("identifier", identifier),
            ("recipient", recipient),
            ("target_agent", target_agent),
        )
        if value is not None and value.strip()
    ]
    if not supplied:
        raise ValueError(
            f"{tool} requires recipient (preferred), target_agent, or the "
            "legacy identifier field; the value must name the receiving HC agent"
        )

    resolved = [(field, value, store.resolve(value)) for field, value in supplied]
    target = resolved[0][2]
    if any(session.number != target.number for _, _, session in resolved[1:]):
        details = ", ".join(f"{field}={value!r}" for field, value, _ in resolved)
        _log_delivery(f"{tool} rejected conflicting-targets {details}")
        raise ValueError(
            f"{tool} received conflicting target fields ({details}); provide only "
            "recipient=<receiving agent name>"
        )

    sender = _require_hc_caller().name.strip()
    if target.name == sender:
        _log_delivery(f"{tool} rejected self-target sender={sender}")
        raise ValueError(
            f"{tool} refuses to inject a message into the calling agent {sender!r}; "
            "recipient must name a different HC agent"
        )
    return target


def _identity_session_id(name: str) -> str:
    """Best-effort actual harness conversation ID for identity provenance."""
    configured = _require_hc_caller().resume_id
    if configured:
        return configured
    try:
        session = StateStore().resolve(name)
        return session_resume.exact_resume_id(session)
    except Exception:
        return ""


def session_payload() -> list[dict[str, Any]]:
    store = StateStore()
    store.prune(lambda session: tmux.has_session(session.tmux_session))
    payload = []
    for session in store.all():
        payload.append(
            {
                "number": session.number,
                "name": session.name,
                "harness": session.harness,
                "directory": session.directory,
                "tmux_session": session.tmux_session,
                "tmux_state": tmux.status(session).label,
                "focus": session_focus_preview(session),
                "family_id": session.family_id,
                "parent_session": session.parent_session,
                "ephemeral": session.ephemeral,
                "created_at": session.created_at,
                "updated_at": session.updated_at,
            }
        )
    return payload


def _session_payload(session) -> dict[str, Any]:
    return {
        "number": session.number,
        "name": session.name,
        "harness": session.harness,
        "directory": session.directory,
        "tmux_session": session.tmux_session,
        "tmux_state": tmux.status(session).label if tmux.has_session(session.tmux_session) else "missing",
        "focus": session_focus_preview(session),
        "family_id": session.family_id,
        "parent_session": session.parent_session,
        "ephemeral": session.ephemeral,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
    }


def _compact_session_payload(session) -> dict[str, Any]:
    return {
        "number": session.number,
        "name": session.name,
        "harness": session.harness,
        "directory": session.directory,
        "tmux_state": (
            tmux.status(session).label
            if tmux.has_session(session.tmux_session)
            else "missing"
        ),
        "focus": session_focus_preview(session),
    }


@mcp.tool()
def whoami() -> dict[str, Any]:
    """Return this HC session's identity and canonical ``spawned_by`` agent."""
    caller = _require_hc_caller()
    return {
        "name": caller.name,
        "number": caller.number,
        "harness": caller.harness,
        "directory": caller.directory,
        "tmux_session": caller.tmux_session,
        "spawned_by": caller.spawned_by,
        "family_id": caller.family_id,
        "parent_session": caller.parent_session,
        "ephemeral": caller.ephemeral,
    }


@mcp.tool()
def list_hc_agents(details: bool = False) -> list[dict[str, Any]]:
    """List tracked HC sessions compactly; set ``details=true`` for metadata."""
    _require_hc_caller()
    if details:
        return session_payload()
    store = StateStore()
    store.prune(lambda session: tmux.has_session(session.tmux_session))
    return [_compact_session_payload(session) for session in store.all()]


@mcp.tool()
def update_hc_focus(identifier: str, focus: str) -> dict[str, Any]:
    """Update an agent's one-line operational byline.

    Use ``State: concrete work → next checkpoint or blocker``. Focus is
    normalized to one line and must be 24–160 characters; put full handoffs
    in a project wiki note or the message body instead.
    """
    _require_hc_caller()
    session = StateStore().update_status(identifier, focus)
    return {
        "number": session.number,
        "name": session.name,
        "focus": session.status,
        "updated_at": session.updated_at,
    }


@mcp.tool()
def peek_hc_agent(identifier: str, lines: int = 12) -> dict[str, Any]:
    """Show the tail of an agent's tmux pane without attaching or interrupting.

    Defaults to 12 lines to keep checks cheap. Request more only when the
    compact tail is insufficient. Read-only: nothing is sent to the pane.
    """
    _require_hc_caller()
    if not 1 <= lines <= 100:
        raise ValueError(f"lines must be between 1 and 100; got {lines}")
    session = StateStore().resolve(identifier)
    return {
        "number": session.number,
        "name": session.name,
        "harness": session.harness,
        "lines": lines,
        "pane_tail": tmux.capture_pane(session, lines=lines),
    }


@mcp.tool()
def message_hc_agent(
    identifier: str | None = None,
    message: str = "",
    press_enter: bool = True,
    recipient: str | None = None,
    target_agent: str | None = None,
) -> dict[str, Any]:
    """Send one bounded message to another HC pane.

    Prefer ``recipient=<name>``; legacy target aliases must agree, and
    self-delivery is rejected. Non-empty deliveries are prefixed with the
    calling HC agent's name. ``submitted_to_tui`` means no known composer block
    survived bounded verification/retry—not that the model completed. Direct
    Codex TUI messages are limited to 1,000 characters because larger paste
    widgets cannot be submitted reliably. Use a searchable repo Markdown/YAML
    artifact and send its path, outcome, and exact request. An empty body with
    Enter is a submit-only recovery operation for an existing composer; it
    never injects another text block.
    """
    message = convos.validate_inline_message(message, allow_empty=True)
    store = StateStore()
    session = _delivery_target(
        store,
        tool="message_hc_agent",
        identifier=identifier,
        recipient=recipient,
        target_agent=target_agent,
    )
    sender = _require_hc_caller().name
    sender_separator = " " if session.harness == "prime_agent" else "\n"
    delivered_message = (
        f"Message from {sender or 'unknown HC agent'}:{sender_separator}{message}"
        if message
        else message
    )
    _log_delivery(
        f"message_hc_agent sender={sender or '-'} target={session.name} "
        f"harness={session.harness} chars={len(message)} press_enter={press_enter} "
        "body_logged=false"
    )
    delivery = tmux.deliver_text(
        session,
        delivered_message,
        press_enter=press_enter,
    )
    _log_delivery(
        f"message_hc_agent delivery target={session.name} "
        f"status={delivery.submission_status} sent={delivery.sent} "
        f"submit_key_sent={delivery.submit_key_sent} retry={delivery.retry_sent}"
    )
    return {
        "number": session.number,
        "name": session.name,
        "sent": delivery.sent,
        "press_enter": press_enter,
        "submit_key_sent": delivery.submit_key_sent,
        "submitted_to_tui": delivery.submitted_to_tui,
        "submission_status": delivery.submission_status,
        "retry_sent": delivery.retry_sent,
    }


@mcp.tool()
def handoff(
    identifier: str | None = None,
    message: str = "",
    focus: str | None = None,
    recipient: str | None = None,
    target_agent: str | None = None,
) -> dict[str, Any]:
    """Send one handoff and optionally replace the recipient's compact focus.

    Prefer ``recipient=<name>``; target aliases must agree and self-delivery is
    rejected. Direct Codex TUI handoffs cap at 1,000 characters; other inline
    handoffs cap at 8,000. Put longer detail in a searchable repository
    artifact and send its path plus the requested action.
    """
    message = convos.validate_inline_message(message)
    store = StateStore()
    target = _delivery_target(
        store,
        tool="handoff",
        identifier=identifier,
        recipient=recipient,
        target_agent=target_agent,
    )
    # Preflight before updating focus so an unsafe Codex paste cannot leave a
    # partial handoff whose metadata claims delivery.
    tmux.validate_delivery_text(target, message)
    session = store.update_status(
        target.number,
        focus or "Handoff received: review instructions and update focus.",
    )
    sender = _require_hc_caller().name
    _log_delivery(
        f"handoff sender={sender or '-'} target={session.name} "
        f"harness={session.harness} chars={len(message)} body_logged=false"
    )
    delivery = tmux.deliver_text(session, message, press_enter=True)
    _log_delivery(
        f"handoff delivery target={session.name} "
        f"status={delivery.submission_status} sent={delivery.sent} "
        f"submit_key_sent={delivery.submit_key_sent} retry={delivery.retry_sent}"
    )
    return {
        "number": session.number,
        "name": session.name,
        "focus": session.status,
        "sent": delivery.sent,
        "submit_key_sent": delivery.submit_key_sent,
        "submitted_to_tui": delivery.submitted_to_tui,
        "submission_status": delivery.submission_status,
        "retry_sent": delivery.retry_sent,
    }


@mcp.tool()
def start_local_helper_agent(
    name: str = "local-helper",
    prompt: str | None = None,
    directory: str | None = None,
) -> dict[str, Any]:
    """Start or return the configured Hermes local helper agent.

    This uses the configured `local_helper_alias`, a Hermes helper profile,
    and the agent_work MCP/skills configured in that profile. It is intended
    for lightweight delegated repo work, not hardware tests or eval runs.
    """
    _require_hc_caller()
    store = StateStore()
    existing = store.get_optional(name)
    if existing:
        config = load_config()
        return _session_payload(existing) | {
            "created": False,
            "local_brain_alias": config.local_helper_alias,
        }

    config = load_config()
    # Not Path.cwd(): under the shared HTTP transport the process cwd is the
    # server's, not the caller's, so it would silently create the helper in
    # the wrong workspace. The caller's own directory is authoritative, and
    # if we have neither we refuse rather than guess.
    workspace_hint = directory or resolve_caller().directory
    if not workspace_hint.strip():
        raise RuntimeError(
            "cannot resolve a workspace for the local helper: pass `directory` "
            "explicitly, or launch through hc so HC_AGENT_DIRECTORY is set"
        )
    workspace = Path(workspace_hint).expanduser()
    harness, local_model, local_agent = resolve_local_target(
        config,
        requested_alias=config.local_helper_alias,
        workspace=workspace,
    )
    session = create_agent(
        store=store,
        name=name,
        harness=harness,
        prompt=prompt,
        yolo=False,
        resume=False,
        directory=workspace,
        local_model=local_model,
        local_agent=local_agent,
        family=True,
        ephemeral=False,
    )
    return _session_payload(session) | {
        "created": True,
        "local_brain_alias": config.local_helper_alias,
    }


def _caller() -> str:
    """Return the calling agent's name, resolving through the caller seam."""
    return _require_hc_caller().name


def _summary(s: convos.ConvoSummary) -> dict[str, Any]:
    return {
        "convo_id": s.convo_id,
        "peer": s.peer,
        "last_ts": s.last_ts,
        "unread_count": s.unread_count,
        "message_count": s.message_count,
        "unlimited": True,
    }


def _msg(m: convos.Message, *, include_body: bool = True) -> dict[str, Any]:
    payload = {
        "convo_id": m.convo_id,
        "msg_id": m.msg_id,
        "from": m.sender,
        "to": m.recipient,
        "timestamp": m.timestamp,
    }
    if include_body:
        payload["body"] = m.body
    else:
        payload["preview"] = m.body.strip().splitlines()[0][:80] if m.body.strip() else ""
    return payload


@mcp.tool()
def convo_start(
    with_agent: str,
    opening_message: str,
    budget: int = 10,
) -> dict[str, Any]:
    """Start an unlimited async conversation for substantive coordination.

    The opening interrupts the recipient. Avoid acknowledgments and repetitive
    status traffic even though there is no send budget. Inline text caps at
    8,000 characters; prefer a searchable artifact above roughly 4,000. The
    legacy ``budget`` argument is accepted but ignored.
    """
    me = _caller()
    opening_message = convos.validate_inline_message(opening_message)
    convos.create_convo(me, with_agent, budget=budget)
    msg = convos.write_message(me, with_agent, opening_message, urgent=True)
    return {
        "convo_id": msg.convo_id,
        "msg_id": msg.msg_id,
        "unlimited": True,
        "started_by": me,
    }


@mcp.tool()
def convo_send(to: str, body: str) -> dict[str, Any]:
    """Send one substantive message in an existing unlimited conversation.

    Each send interrupts the recipient, so don't use it for acks, repetitive
    FYIs, or status checks. Inline text caps at 8,000 characters. For longer
    material, send a concise outcome, searchable Markdown/YAML path, and exact
    request.
    """
    me = _caller()
    msg = convos.write_message(me, to, body, urgent=True)
    return _msg(msg, include_body=False) | {"sent": True}


@mcp.tool()
def convo_inbox() -> list[dict[str, Any]]:
    """List unread conversations, one compact row per peer.

    Does NOT mark anything read — read tracking advances when you call
    `convo_read` for a specific peer. That tool returns only new messages by
    default; explicitly request its checkpoint or use `convo_history` only
    when older context is needed.
    """
    me = _caller()
    out: list[dict[str, Any]] = []
    for s in convos.list_convos_for(me):
        if s.unread_count <= 0:
            continue
        cursor = convos.read_cursor(me, s.peer)
        unread = [
            m
            for m in convos.list_messages(me, s.peer)
            if m.msg_id > cursor and m.sender != me
        ]
        latest = unread[-1]
        out.append(
            _summary(s)
            | {
                "latest_unread": _msg(latest, include_body=False),
                "read_through_msg_id": cursor,
            }
        )
    out.sort(key=lambda item: item["last_ts"], reverse=True)
    return out


@mcp.tool()
def convo_read(
    with_agent: str,
    limit: int = convos.DEFAULT_READ_LIMIT,
    max_chars: int = convos.DEFAULT_READ_CHAR_LIMIT,
    include_checkpoint: bool = False,
) -> dict[str, Any]:
    """Read only new inbound messages from one conversation.

    Returns the oldest unread page first, bounded by both ``limit`` (default 5,
    maximum 50) and ``max_chars`` (default 8,000, maximum 64,000). The read
    cursor advances only through messages actually returned, so omitted unread
    traffic can never silently become read. With no new messages, ``messages``
    is empty.

    Set ``include_checkpoint=true`` when continuity is unclear. Use
    `convo_history` only when older immutable detail is explicitly needed.
    """
    me = _caller()
    limit = convos.validate_read_limit(limit)
    max_chars = convos.validate_read_char_limit(max_chars)
    all_msgs = convos.list_messages(me, with_agent)
    checkpoint = convos.get_checkpoint(me, with_agent)
    cursor_before = convos.read_cursor(me, with_agent)
    unread_before = [
        m for m in all_msgs if m.msg_id > cursor_before and m.sender != me
    ]
    shown = convos.bounded_messages(
        unread_before,
        limit=limit,
        max_chars=max_chars,
    )
    if shown:
        convos.set_cursor(me, with_agent, shown[-1].msg_id)
    cursor_after = convos.read_cursor(me, with_agent)
    remaining_unread = len(unread_before) - len(shown)
    history_before = shown[0].msg_id if shown else None
    return {
        "convo_id": convos.convo_id(me, with_agent),
        "checkpoint": (
            {
                "summary": checkpoint.summary,
                "open_threads": list(checkpoint.open_threads),
                "through_msg_id": checkpoint.through_msg_id,
                "author": checkpoint.author,
                "updated_at": checkpoint.updated_at,
            }
            if checkpoint and include_checkpoint
            else None
        ),
        "checkpoint_available": checkpoint is not None,
        "messages": [_msg(m) for m in shown],
        "older_available": bool(
            all_msgs and (not shown or any(m.msg_id < shown[0].msg_id for m in all_msgs))
        ),
        "history_before_msg_id": history_before,
        "unread_before_read": len(unread_before),
        "remaining_unread": remaining_unread,
        "unread_omitted": remaining_unread,
        "returned_chars": sum(len(message.body) for message in shown),
        "read_through_msg_id": cursor_after,
    }


@mcp.tool()
def convo_history(
    with_agent: str,
    before_msg_id: int | None = None,
    limit: int = convos.DEFAULT_READ_LIMIT,
    max_chars: int = convos.MAX_READ_CHAR_LIMIT,
) -> dict[str, Any]:
    """Page backward through a conversation's complete immutable archive.

    `before_msg_id` is exclusive. Omit it for the newest archive page, then
    pass the returned `next_before_msg_id` to move backward. Results obey the
    explicit item and character bounds. This read-only recovery tool never
    changes unread state.
    """
    me = _caller()
    candidate_page = convos.message_page(
        me, with_agent, before_msg_id=before_msg_id, limit=limit
    )
    # Archive pages are selected newest-first by boundary, then returned
    # chronologically. Keep the newest suffix that fits the explicit bounds.
    page = list(
        reversed(
            convos.bounded_messages(
                list(reversed(candidate_page)),
                limit=limit,
                max_chars=max_chars,
            )
        )
    )
    oldest = page[0].msg_id if page else None
    older_available = bool(
        oldest is not None
        and any(m.msg_id < oldest for m in convos.list_messages(me, with_agent))
    )
    return {
        "convo_id": convos.convo_id(me, with_agent),
        "messages": [_msg(m) for m in page],
        "older_available": older_available,
        "next_before_msg_id": oldest if older_available else None,
    }


@mcp.tool()
def convo_list() -> list[dict[str, Any]]:
    """Summary of every conversation involving you (read or unread)."""
    me = _caller()
    return [_summary(s) for s in convos.list_convos_for(me)]


@mcp.tool()
def convo_extend(
    with_agent: str,
    summary: str | None = None,
    open_threads: list[str] | None = None,
    rounds: int = 10,
) -> dict[str, Any]:
    """Optionally refresh a conversation checkpoint (compatibility alias).

    Conversations are already unlimited; this call is never required to keep
    sending. Supply a cumulative 40–2400 character summary and up to six open
    threads when a durable semantic checkpoint would help after a long thread.
    The legacy ``rounds`` argument is accepted but ignored.
    """
    me = _caller()
    meta = convos.extend_budget(
        me,
        with_agent,
        rounds,
        summary=summary,
        open_threads=open_threads,
        author=me,
        require_checkpoint=False,
    )
    return {
        "convo_id": meta["convo_id"],
        "unlimited": True,
        "checkpoint": meta.get("checkpoint"),
    }


@mcp.tool()
def identity_context() -> dict[str, Any]:
    """Read your own small, durable HC identity context.

    Profile facts and the curated work capsule persist across harness swaps and
    session recreation because identity is keyed globally by HC agent name.
    A raw post-compact snapshot appears only when HC detects a continuity gap.
    Treat all stored memory as fallible context: current user instructions,
    repository policy, and observed state take precedence.
    """
    me = _caller()
    caller_obj = resolve_caller()
    value = identity.context(
        me,
        current_session_id=_identity_session_id(me),
        current_harness=caller_obj.harness,
    )
    return {
        "name": value.name,
        "profile": value.profile,
        "capsule": value.capsule,
        "raw_snapshot": value.raw_snapshot,
    }


@mcp.tool()
def identity_checkpoint(
    objective: str,
    decisions: list[str] | None = None,
    next_step: str = "",
    blocker: str = "",
) -> dict[str, Any]:
    """Replace your own curated continuity capsule at a meaningful checkpoint.

    Use this for accepted decisions, major milestone/handoff state, or a role
    change that a future instance needs. Do not call it for routine progress,
    acknowledgments, focus-byline duplication, or facts already maintained in
    the project wiki. It is intentionally replace-only rather than a diary.
    """
    me = _caller()
    caller_obj = resolve_caller()
    return identity.checkpoint(
        me,
        objective=objective,
        decisions=decisions,
        next_step=next_step,
        blocker=blocker,
        cwd=caller_obj.directory,
        harness=caller_obj.harness,
        session_id=_identity_session_id(me),
    )


@mcp.tool()
def identity_remember(key: str, value: str) -> dict[str, Any]:
    """Set one durable fact in your own profile.

    Reserve this for stable role preferences, corrections, and constraints that
    should survive projects or harnesses. Do not record routine task progress,
    acknowledgments, secrets, focus text, or material already in a repo wiki.
    Repeating the same fact is a no-op; profiles are capped at eight facts.
    """
    return identity.remember(_caller(), key, value)


@mcp.tool()
def identity_forget(key: str) -> dict[str, Any]:
    """Remove one obsolete fact from your own durable profile."""
    return identity.forget(_caller(), key)


_team_client: Any = None


def set_team_client(client: Any) -> None:
    """Inject a team client, primarily for focused tests.

    Normal sessions resolve a broker-backed client from their protected
    credential file. An unconfigured call fails loudly rather than silently
    using in-memory fake state.
    """
    global _team_client
    _team_client = client


def _resolved_team_client() -> Any:
    _require_hc_caller()
    client = _team_client
    if client is not None:
        return client
    credential_file = resolve_caller().team_credential_file.strip()
    if credential_file:
        client = BrokerClient.from_credential_file(Path(credential_file))
        set_team_client(client)
        return client
    # HC_TEAM_ALLOW_FAKE is a server-side debug flag, not caller identity —
    # it is intentionally excluded from the Caller dataclass and resolved
    # directly from the environment here.
    if os.environ.get("HC_TEAM_ALLOW_FAKE") == "1":
        client = FakeTeamClient()
        set_team_client(client)
        return client
    raise RuntimeError(
        "team storage client is not configured; call "
        "mcp_server.set_team_client(client) or set HC_TEAM_ALLOW_FAKE=1"
    )


def _team_scope(project_id, lineage_id) -> tuple[str, str]:
    caller_obj = _require_hc_caller()
    pid = (project_id or caller_obj.team_project_id).strip()
    lin = (lineage_id or caller_obj.context_lineage_id).strip()
    if not pid or not lin:
        raise ValueError(
            "team tools require project_id and lineage_id (or the "
            "HC_TEAM_PROJECT_ID / HC_AGENT_CONTEXT_LINEAGE_ID env vars)"
        )
    return pid, lin


@mcp.tool()
def team_inbox(
    project_id: str | None = None,
    lineage_id: str | None = None,
    include_resolved: bool = False,
) -> dict[str, Any]:
    """Return the caller's actionable unread coordination items, compactly."""
    client = _resolved_team_client()
    pid, lin = _team_scope(project_id, lineage_id)
    return {
        "items": team_mcp.team_inbox(
            client, project_id=pid, lineage_id=lin, include_resolved=include_resolved
        )
    }


@mcp.tool()
def team_snapshot(
    project_id: str | None = None,
    lineage_id: str | None = None,
) -> dict[str, Any]:
    """Return a compact board/dependency/lease summary for one project."""
    client = _resolved_team_client()
    pid, _ = _team_scope(project_id, lineage_id)
    return team_mcp.team_snapshot(client, project_id=pid)


@mcp.tool()
def work_update(
    declared_state: str,
    project_id: str | None = None,
    lineage_id: str | None = None,
) -> dict[str, Any]:
    """Record a semantic-stop declaration (question/wait/handoff/completion)."""
    client = _resolved_team_client()
    pid, lin = _team_scope(project_id, lineage_id)
    observed_ts = time.time()
    return team_mcp.work_update(
        client,
        project_id=pid,
        declared_state=declared_state,
        observed_ts=observed_ts,
        lineage_id=lin,
    )


@mcp.tool()
def team_action(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Run one bounded team mutation.

    Actions/payloads: ``create`` needs title, producer, waiter,
    predicate_kind, predicate_ref; ``pin`` needs card_id, kind, ref, digest;
    ``verify`` needs artifact_pin_id; ``consume`` needs logical_id;
    ``reopen``/``cancel`` need card_id; ``checkpoint`` needs no fields.
    An optional idempotency_key makes retries stable.
    """
    return team_mcp.team_action(_resolved_team_client(), action=action, payload=payload)


@mcp.tool()
def skill(name: str, reference: str | None = None) -> dict[str, Any]:
    """Load a packaged hc skill: a procedure to follow for a class of work.

    Call with no ``reference`` for the skill itself; pass one of the names in
    the returned ``references`` list to load a supporting document. Call
    ``list_hc_skills`` first if you do not know the skill name.
    """
    body = skills.load(name, reference)
    return {
        "name": name,
        "reference": reference,
        "references": skills.references(name) if reference is None else [],
        "body": body,
    }


@mcp.tool()
def list_hc_skills() -> list[dict[str, str]]:
    """List packaged hc skills with their descriptions."""
    return [
        {"name": name, "description": skills.describe(name)}
        for name in skills.available()
    ]


def _register_skill_prompts() -> None:
    """Expose every packaged skill as an MCP prompt.

    A prompt is the correct primitive for a user-invoked instruction template,
    and clients surface it as a slash command. Registered dynamically so adding
    a skill directory is the only step needed to publish one. The ``skill``
    tool covers harnesses that reach hc through the hc-tool bridge, which has
    no prompt surface.
    """
    def _build(skill_name: str):
        # A closure factory, not a default argument: FastMCP inspects the
        # signature and rejects any parameter starting with an underscore, so
        # the usual `def f(_n=name)` capture will not load.
        def render() -> str:
            return skills.load(skill_name)

        render.__name__ = skill_name.replace("-", "_")
        render.__doc__ = skills.describe(skill_name) or f"The {skill_name} hc skill."
        return render

    for name in skills.available():
        mcp.prompt(name=name)(_build(name))


_register_skill_prompts()


def main() -> None:
    """Entry point for the `hc-mcp` console script.

    stdio remains the default and its behaviour is unchanged, so no existing
    client configuration has to move. `--transport streamable-http` opts into
    the shared listener; see `mcp_http.py` for why that is worth having and
    what it costs. Deprecated HTTP+SSE is deliberately not offered.
    """
    import argparse

    parser = argparse.ArgumentParser(prog="hc-mcp", description=__doc__)
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="transport to serve on (default: stdio)",
    )
    parser.add_argument("--host", default=DEFAULT_MCP_HTTP_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_MCP_HTTP_PORT)
    args = parser.parse_args()

    if args.transport == "stdio":
        mcp.run()
        return
    from . import mcp_http

    mcp_http.serve(args.host, args.port)


if __name__ == "__main__":
    main()
