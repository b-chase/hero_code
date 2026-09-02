"""Pure, evidence-bearing team notification safety and dispatch planning.

This module owns the fail-closed safe-boundary classifier, per-harness
directive spelling/caps, passive-first dispatch planning, and the exactly-once
consumption decision. It is storage-agnostic: writes go through the
``TeamClient``/``TeamReader`` protocols in ``team_client``. The immutable
ledger belongs to ``team_store`` (Hector-owned). No startup hooks, general
threads, or resource automation are implemented here (schema-reserved).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Protocol

from .team_client import ConsumptionResult, TeamClient, TeamReader

SAFE_BOUNDARY_POLL_INTERVAL_S = 0.4
ADAPTER_VERSION = "0.2"

# prime-agent renders a paste chip ("[paste #N ...]") once a direct injection
# exceeds ~1000 chars or 10 lines; like Codex's paste widget, it can swallow an
# Enter. Keep its directive under that ceiling.
_DIRECTIVE_CHAR_LIMITS: dict[str, int] = {"codex": 1000, "prime_agent": 1000}
DEFAULT_DIRECTIVE_CHAR_LIMIT = 8000

_BACKOFF_BASE_S = 5.0
_BACKOFF_CAP_S = 300.0

_SPINNER_CHARS = frozenset("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⠿⣿▌⠁⠂⠄⡀⢀⠃⢂")
_ACTIVE_TAIL_MARKERS = (
    "• Working (",
    "esc to interrupt",
    "esc interrupt",
    "ctrl+c to interrupt",
    # prime-agent renders a pinned braille loader above its hint line while a
    # turn runs; the braille itself is already in _SPINNER_CHARS. These are the
    # textual cues around it.
    "esc to cancel",
    "to interrupt",
)


class DirectiveOversize(ValueError):
    """A built directive exceeds the target harness's safe inline limit."""


@dataclass(frozen=True)
class BoundaryVerdict:
    classification: str
    reason_codes: tuple[str, ...]
    harness_adapter_version: str
    pane_digest_before: str
    observation_time_before: float
    pane_digest_after: str
    observation_time_after: float
    pane_stable: bool
    composer_empty: bool | None
    active_turn: bool | None


@dataclass(frozen=True)
class DispatchDecision:
    action: str
    attempt_no: int
    next_eligible_at: float | None
    reason_codes: tuple[str, ...]
    directive: str | None


def pane_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def team_tool_name(harness: str) -> str:
    """Per-harness tool spelling for the bounded team inbox surface.

    prime_agent has no MCP server: its tools are registered by the generated
    extension and namespaced `hc_*` (D3), with no `mcp__hc__` prefix.
    """
    if harness in {"gemini", "antigravity"}:
        return "mcp_hc_team_inbox"
    if harness in {"opencode", "prime_agent"}:
        return "hc_team_inbox"
    return "mcp__hc__team_inbox"


def directive_char_limit(harness: str) -> int:
    return _DIRECTIVE_CHAR_LIMITS.get(harness, DEFAULT_DIRECTIVE_CHAR_LIMIT)


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_DIM = re.compile(r"\x1b\[(?:[0-9;]*;)?2(?:;[0-9;]*)?m")


def _plain(text: str) -> str:
    return _ANSI_ESCAPE.sub("", text)


def _last_prompt_empty(pane: str, marker: str) -> bool | None:
    lines = pane.splitlines()
    for line in reversed(lines):
        stripped = _plain(line).strip()
        if not stripped.startswith(marker):
            continue
        rest = " ".join(stripped[len(marker):].split())
        return rest == ""
    return None


_PROMPT_MARKERS: dict[str, tuple[str, ...]] = {
    "codex": ("›",),
    "opencode": ("❯",),
    "claude": ("›", "❯"),
    "antigravity": ("❯",),
    # prime_agent is *not* here: its composer prompt (" >  ") is handled by
    # _detect_prime_agent_composer_empty, which anchors to the last line rather
    # than a bare ">" prefix match (see Fix 4). Leaving ">" here would fail open
    # on markdown blockquotes in scrollback.
}

_OPENCODE_IDLE_BORDER = ("ctrl+p", "commands")
_OPENCODE_COMPOSER_ROWS = ("┃", "│")

def _detect_codex_composer_empty(pane: str) -> bool | None:
    for line in reversed(pane.splitlines()):
        stripped = _plain(line).strip()
        if not stripped.startswith("›"):
            continue
        rest = " ".join(stripped[1:].split())
        if rest == "":
            return True
        # `capture-pane -e` preserves Codex's dim SGR on placeholder text.
        # Wording is deliberately irrelevant: real unsent input such as
        # "Review this PR" can share a suggestion verb but is not dim.
        if _ANSI_DIM.search(line) is not None:
            return True
        return False
    return None


def _detect_opencode_composer_empty(pane: str) -> bool | None:
    lines = pane.splitlines()
    has_idle_border = any(
        token in _plain(line) for line in lines for token in _OPENCODE_IDLE_BORDER
    )
    has_composer_row = any(
        _plain(line).strip() in _OPENCODE_COMPOSER_ROWS for line in lines
    )
    if has_idle_border and has_composer_row:
        return True
    for marker in _PROMPT_MARKERS["opencode"]:
        result = _last_prompt_empty(pane, marker)
        if result is not None:
            return result
    return None


def _detect_prime_agent_composer_empty(pane: str) -> bool | None:
    """Whether prime-agent's composer is empty.

    prime-agent's composer prompt is a ``>  `` (a ``>`` followed by *at least
    two spaces*) on one of the last few lines of the pane — never ``lines[-1]``,
    which is the status bar (``← agents/resume  Gemma4 ...  5.5k (4%)``). The
    daemon forwards the full capture-pane text, which also contains ``>``
    elsewhere — markdown blockquotes, diff/quote lines, shell continuations —
    so a bare ``>`` prefix match fails open.

    Anchor to a small bottom window, skip blank lines, and require ``>`` + two
    spaces after lstrip. That two-space shape is the discriminator: a markdown
    blockquote is ``> text`` (one space), a shell continuation is bare ``>``,
    and neither has the dim suggestion placeholder that marks a real idle
    composer. Anything we cannot classify returns None so the caller fails
    closed.
    """
    lines = pane.splitlines()
    # The status bar is the actual last line, so scan a small bottom window
    # rather than just lines[-1].
    for raw in reversed(lines[-6:]):
        plain = _plain(raw)
        if not plain.strip():
            continue
        body = plain.lstrip()
        if not re.match(r"^>\s\s", body):
            continue
        rest = body[1:].strip()
        if rest == "":
            return True
        # A dim-only remainder is the suggestion placeholder, not real input.
        # Match dim SGR like Codex does, and also prime-agent's truecolor muted
        # placeholder (38;2;113;113;122).
        if _ANSI_DIM.search(raw) is not None or "38;2;113;113;122" in raw:
            return True
        return False
    return None


def _detect_composer_empty(harness: str, pane: str) -> bool | None:
    if harness == "codex":
        return _detect_codex_composer_empty(pane)
    if harness == "prime_agent":
        return _detect_prime_agent_composer_empty(pane)
    if harness == "opencode":
        return _detect_opencode_composer_empty(pane)
    markers = _PROMPT_MARKERS.get(harness, ())
    for marker in markers:
        result = _last_prompt_empty(pane, marker)
        if result is not None:
            return result
    return None


def _last_nonempty_tail(pane: str, limit: int = 8) -> str:
    lines = [_plain(line) for line in pane.splitlines() if _plain(line).strip()]
    return "\n".join(lines[-limit:])


def _detect_active_turn(harness: str, pane: str) -> bool | None:
    tail = _last_nonempty_tail(pane)
    if any(ch in tail for ch in _SPINNER_CHARS):
        return True
    if any(marker.casefold() in tail.casefold() for marker in _ACTIVE_TAIL_MARKERS):
        return True
    if _detect_composer_empty(harness, pane) is True:
        return False
    return None


def classify(
    harness: str,
    *,
    attached: bool,
    before: str,
    after: str,
    before_ts: float,
    after_ts: float,
    interval_s: float = SAFE_BOUNDARY_POLL_INTERVAL_S,
    adapter_version: str = ADAPTER_VERSION,
) -> BoundaryVerdict:
    """Return a fail-closed safe-boundary verdict over two observations."""
    reasons: list[str] = []
    before_digest = pane_digest(before)
    after_digest = pane_digest(after)
    stable = before_digest == after_digest

    sufficient_interval = (after_ts - before_ts) >= interval_s
    composer_empty = _detect_composer_empty(harness, after)
    active_turn = _detect_active_turn(harness, after)

    if attached:
        classification = "unsafe"
        reasons.append("attached_client")
    elif not sufficient_interval:
        classification = "unknown"
        stable = False
        reasons.append("pane_stable_insufficient_interval")
    elif composer_empty is False:
        classification = "unsafe"
        reasons.append("composer_nonempty")
    elif active_turn is True:
        classification = "unsafe"
        reasons.append("active_turn")
    elif not stable:
        classification = "unsafe"
        reasons.append("pane_unstable")
    elif composer_empty is None or active_turn is None:
        classification = "unknown"
        reasons.append("unknown_signal")
        if composer_empty is None:
            reasons.append("composer_empty_unknown")
        if active_turn is None:
            reasons.append("active_turn_unknown")
    else:
        classification = "safe"

    return BoundaryVerdict(
        classification=classification,
        reason_codes=tuple(reasons),
        harness_adapter_version=adapter_version,
        pane_digest_before=before_digest,
        observation_time_before=before_ts,
        pane_digest_after=after_digest,
        observation_time_after=after_ts,
        pane_stable=stable,
        composer_empty=composer_empty,
        active_turn=active_turn,
    )


def is_injectable(verdict: BoundaryVerdict, delivery_mode: str) -> bool:
    return delivery_mode == "active_eligible" and verdict.classification == "safe"


def _backoff(attempt_no: int) -> float:
    delay = _BACKOFF_BASE_S * (2.0 ** max(attempt_no - 1, 0))
    return min(delay, _BACKOFF_CAP_S)


def _build_directive(
    *, harness: str, logical_id: str, sender: str, unread: int
) -> str:
    tool = team_tool_name(harness)
    return (
        f"Verified resolution from {sender} (logical {logical_id}, "
        f"{unread} unread). Open it with `{tool}` and decide whether to act."
    )


def plan_dispatch(
    *,
    delivery_mode: str,
    classification: str,
    reason_codes: tuple[str, ...],
    harness: str,
    logical_id: str,
    sender: str,
    attempt_no: int,
    now: float,
    unread: int = 1,
) -> DispatchDecision:
    """Decide passive vs active-directive delivery for one notification."""
    if delivery_mode != "active_eligible":
        return DispatchDecision(
            action="passive",
            attempt_no=attempt_no,
            next_eligible_at=None,
            reason_codes=("delivery_mode_passive",),
            directive=None,
        )
    if classification != "safe":
        return DispatchDecision(
            action="passive",
            attempt_no=attempt_no,
            next_eligible_at=now + _backoff(attempt_no),
            reason_codes=reason_codes,
            directive=None,
        )

    directive = _build_directive(
        harness=harness,
        logical_id=logical_id,
        sender=sender,
        unread=unread,
    )
    limit = directive_char_limit(harness)
    if len(directive) > limit:
        raise DirectiveOversize(
            f"built directive is {len(directive)} chars; {harness} safe limit "
            f"is {limit}. Put the detail in an artifact and send only a pointer."
        )
    return DispatchDecision(
        action="active_directive",
        attempt_no=attempt_no,
        next_eligible_at=None,
        reason_codes=("safe_boundary_met",),
        directive=directive,
    )


def consume_exactly_once(
    client: TeamClient,
    *,
    project_id: str,
    logical_key: str,
    consumer_lineage_id: str,
    idempotency_key: str,
    now: float,
) -> ConsumptionResult:
    """Claim consumption at most once per (lineage, logical_key)."""
    for c in client.list_consumptions(project_id, consumer_lineage_id):
        if c.logical_key == logical_key:
            if c.idempotency_key == idempotency_key:
                return ConsumptionResult(consumed=True, conflict=False)
            return ConsumptionResult(
                consumed=False, conflict=True, reason="idempotency_conflict"
            )
    return client.insert_consumption(
        project_id=project_id,
        logical_key=logical_key,
        consumer_lineage_id=consumer_lineage_id,
        idempotency_key=idempotency_key,
        consumed_at=now,
    )


def begin_dispatch(
    client: TeamClient,
    *,
    project_id: str,
    notification_id: str,
    from_state: str,
    attempt_no: int,
) -> None:
    """Commit ``dispatching`` before any pane injection (exactly-once gate)."""
    client.transition_notification(
        project_id, notification_id, from_state, "dispatching"
    )
    client.record_attempt(
        project_id, notification_id, attempt_no, "dispatching"
    )


def mark_delivery_outcome(
    client: TeamClient,
    *,
    project_id: str,
    notification_id: str,
    attempt_no: int,
    delivered: bool,
) -> None:
    """Record the final delivery outcome; a crash/unknown stays ambiguous."""
    if delivered:
        client.record_attempt(project_id, notification_id, attempt_no, "delivered")
        client.transition_notification(
            project_id, notification_id, "dispatching", "delivered"
        )
    else:
        client.record_attempt(
            project_id, notification_id, attempt_no, "ambiguous"
        )
        client.transition_notification(
            project_id, notification_id, "dispatching", "ambiguous"
        )
