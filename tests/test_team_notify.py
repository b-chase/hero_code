from pathlib import Path

import pytest

from hero_code import team_notify as tn
from hero_code import team_mcp
from hero_code import mcp_server
from hero_code.state import StateStore
from hero_code.team_client import FakeTeamClient, InboxItem

IDLE_CODEX = "some output\n› \n"
BUSY_SPINNER_CODEX = "streaming\n⠋ thinking\n"
TYPING_CODEX = "output\n› hello\n"


def test_classify_safe_on_idle_detached_stable_pane() -> None:
    v = tn.classify(
        "codex",
        attached=False,
        before=IDLE_CODEX,
        after=IDLE_CODEX,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "safe"
    assert v.pane_stable is True
    assert v.composer_empty is True
    assert v.active_turn is False


def test_classify_unsafe_when_human_client_attached() -> None:
    v = tn.classify(
        "codex",
        attached=True,
        before=IDLE_CODEX,
        after=IDLE_CODEX,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "unsafe"
    assert "attached_client" in v.reason_codes


def test_classify_unknown_when_poll_interval_insufficient() -> None:
    v = tn.classify(
        "codex",
        attached=False,
        before=IDLE_CODEX,
        after=IDLE_CODEX,
        before_ts=0.0,
        after_ts=0.2,
    )
    assert v.classification == "unknown"
    assert "pane_stable_insufficient_interval" in v.reason_codes


def test_classify_unknown_on_harness_without_evidence_recognition() -> None:
    v = tn.classify(
        "shell",
        attached=False,
        before=IDLE_CODEX,
        after=IDLE_CODEX,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "unknown"
    assert "composer_empty_unknown" in v.reason_codes


def test_classify_safe_on_idle_claude_fixture() -> None:
    idle = "task output\n› \n"
    v = tn.classify(
        "claude",
        attached=False,
        before=idle,
        after=idle,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "safe"
    assert v.composer_empty is True
    assert v.active_turn is False


def test_classify_unsafe_on_busy_claude_fixture() -> None:
    busy = "▶ running tests\n⠋ preparing\n"
    v = tn.classify(
        "claude",
        attached=False,
        before=busy,
        after=busy,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "unsafe"
    assert "active_turn" in v.reason_codes


def test_classify_unsafe_on_claude_composer_nonempty() -> None:
    typing = "out\n› deploy the fix\n"
    v = tn.classify(
        "claude",
        attached=False,
        before=typing,
        after=typing,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "unsafe"
    assert "composer_nonempty" in v.reason_codes


def test_classify_safe_on_idle_antigravity_fixture() -> None:
    idle = "result\n❯\n"
    v = tn.classify(
        "antigravity",
        attached=False,
        before=idle,
        after=idle,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "safe"
    assert v.composer_empty is True


def test_classify_unknown_on_unrecognized_antigravity_status() -> None:
    unrecognized = ">>> unusual status line\n"
    v = tn.classify(
        "antigravity",
        attached=False,
        before=unrecognized,
        after=unrecognized,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "unknown"


def test_classify_unsafe_when_pane_unstable_across_polls() -> None:
    v = tn.classify(
        "codex",
        attached=False,
        before="a\n› \n",
        after="b\n› \n",
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "unsafe"
    assert "pane_unstable" in v.reason_codes


def test_classify_unsafe_when_composer_nonempty() -> None:
    v = tn.classify(
        "codex",
        attached=False,
        before=TYPING_CODEX,
        after=TYPING_CODEX,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "unsafe"
    assert "composer_nonempty" in v.reason_codes


def test_classify_unsafe_when_active_turn_spinner() -> None:
    v = tn.classify(
        "codex",
        attached=False,
        before=BUSY_SPINNER_CODEX,
        after=BUSY_SPINNER_CODEX,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "unsafe"
    assert "active_turn" in v.reason_codes


def test_is_injectable_requires_active_eligible_and_safe() -> None:
    safe = tn.classify(
        "codex",
        attached=False,
        before=IDLE_CODEX,
        after=IDLE_CODEX,
        before_ts=0.0,
        after_ts=0.5,
    )
    unsafe = tn.classify(
        "codex",
        attached=True,
        before=IDLE_CODEX,
        after=IDLE_CODEX,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert tn.is_injectable(safe, "active_eligible") is True
    assert tn.is_injectable(safe, "passive") is False
    assert tn.is_injectable(unsafe, "active_eligible") is False


def test_plan_dispatch_passive_mode_never_injects() -> None:
    d = tn.plan_dispatch(
        delivery_mode="passive",
        classification="safe",
        reason_codes=(),
        harness="codex",
        logical_id="L1",
        sender="ventris",
        attempt_no=1,
        now=100.0,
    )
    assert d.action == "passive"
    assert d.directive is None
    assert d.next_eligible_at is None
    assert "delivery_mode_passive" in d.reason_codes


def test_plan_dispatch_unsafe_stays_passive_with_retry() -> None:
    d = tn.plan_dispatch(
        delivery_mode="active_eligible",
        classification="unknown",
        reason_codes=("attached_client",),
        harness="codex",
        logical_id="L1",
        sender="ventris",
        attempt_no=1,
        now=100.0,
    )
    assert d.action == "passive"
    assert d.directive is None
    assert d.next_eligible_at is not None and d.next_eligible_at > 100.0


def test_plan_dispatch_safe_produces_bounded_directive() -> None:
    d = tn.plan_dispatch(
        delivery_mode="active_eligible",
        classification="safe",
        reason_codes=("safe_boundary_met",),
        harness="opencode",
        logical_id="L1",
        sender="ventris",
        attempt_no=1,
        now=100.0,
    )
    assert d.action == "active_directive"
    assert d.directive is not None
    assert "hc_team_inbox" in d.directive
    assert "L1" in d.directive
    assert d.next_eligible_at is None


def test_plan_dispatch_respects_codex_char_cap(monkeypatch) -> None:
    monkeypatch.setattr(tn, "_DIRECTIVE_CHAR_LIMITS", {"codex": 10})
    with pytest.raises(tn.DirectiveOversize):
        tn.plan_dispatch(
            delivery_mode="active_eligible",
            classification="safe",
            reason_codes=(),
            harness="codex",
            logical_id="L1",
            sender="ventris",
            attempt_no=1,
            now=100.0,
        )


def test_team_tool_name_mapping() -> None:
    assert tn.team_tool_name("opencode") == "hc_team_inbox"
    assert tn.team_tool_name("antigravity") == "mcp_hc_team_inbox"
    assert tn.team_tool_name("claude") == "mcp__hc__team_inbox"
    assert tn.team_tool_name("codex") == "mcp__hc__team_inbox"


def test_consume_exactly_once_idempotent_replay() -> None:
    store = FakeTeamClient()
    a = tn.consume_exactly_once(
        store,
        project_id="P",
        logical_key="L1",
        consumer_lineage_id="ventris",
        idempotency_key="k1",
        now=1.0,
    )
    assert a.consumed is True and a.conflict is False
    b = tn.consume_exactly_once(
        store,
        project_id="P",
        logical_key="L1",
        consumer_lineage_id="ventris",
        idempotency_key="k1",
        now=2.0,
    )
    assert b.consumed is True and b.conflict is False
    c = tn.consume_exactly_once(
        store,
        project_id="P",
        logical_key="L1",
        consumer_lineage_id="ventris",
        idempotency_key="different",
        now=3.0,
    )
    assert c.consumed is False and c.conflict is True
    assert c.reason == "idempotency_conflict"


def test_dispatch_state_machine_never_reinjects_ambiguous(monkeypatch) -> None:
    store = FakeTeamClient()
    store.put_notification("n1", "queued")
    tn.begin_dispatch(
        store, project_id="P", notification_id="n1", from_state="queued", attempt_no=1
    )
    tn.mark_delivery_outcome(
        store, project_id="P", notification_id="n1", attempt_no=1, delivered=False
    )
    assert store.notifications["n1"]["state"] == "ambiguous"


def test_begin_dispatch_preserves_exactly_once_state(monkeypatch) -> None:
    store = FakeTeamClient()
    store.put_notification("n1", "queued")
    tn.begin_dispatch(
        store, project_id="P", notification_id="n1", from_state="queued", attempt_no=1
    )
    tn.mark_delivery_outcome(
        store, project_id="P", notification_id="n1", attempt_no=1, delivered=True
    )
    assert store.notifications["n1"]["state"] == "delivered"


def test_work_update_validates_declared_state() -> None:
    store = FakeTeamClient()
    with pytest.raises(ValueError, match="declared_state"):
        team_mcp.work_update(
            store,
            project_id="P",
            declared_state="banana",
            observed_ts=1.0,
            lineage_id="ventris",
        )
    team_mcp.work_update(
        store,
        project_id="P",
        declared_state="waiting",
        observed_ts=1.0,
        lineage_id="ventris",
    )


def test_team_post_is_deferred_and_fails_loudly() -> None:
    with pytest.raises(NotImplementedError, match="deferred"):
        team_mcp.team_post(thread="t", body="hello")


def test_team_inbox_returns_compact_unread() -> None:
    store = FakeTeamClient()
    store.put_inbox(
        "P",
        "ventris",
        InboxItem(
            logical_id="L1",
            kind="resolution",
            subject="deploy digest pinned",
            sender="alex",
            delivery_mode="passive",
            state="queued",
        ),
    )
    items = team_mcp.team_inbox(store, project_id="P", lineage_id="ventris")
    assert items == [
        {
            "logical_id": "L1",
            "kind": "resolution",
            "subject": "deploy digest pinned",
            "sender": "alex",
            "state": "queued",
        }
    ]


def test_mcp_team_tools_fail_loud_without_client(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    StateStore(tmp_path / "state").create("alice", "codex", tmp_path)
    monkeypatch.setenv("HC_AGENT_NAME", "alice")
    monkeypatch.delenv("HC_TEAM_ALLOW_FAKE", raising=False)
    with pytest.raises(RuntimeError, match="not configured"):
        mcp_server.team_inbox(project_id="P", lineage_id="v")


def test_mcp_team_inbox_with_injected_client(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    StateStore(tmp_path / "state").create("alice", "codex", tmp_path)
    monkeypatch.setenv("HC_AGENT_NAME", "alice")
    monkeypatch.delenv("HC_TEAM_ALLOW_FAKE", raising=False)
    store = FakeTeamClient()
    store.put_inbox(
        "P",
        "v",
        InboxItem(
            logical_id="L1",
            kind="resolution",
            subject="pinned",
            sender="alex",
            delivery_mode="passive",
            state="queued",
        ),
    )
    monkeypatch.setattr(mcp_server, "_team_client", store)
    res = mcp_server.team_inbox(project_id="P", lineage_id="v")
    assert len(res["items"]) == 1
    assert res["items"][0]["logical_id"] == "L1"


IDLE_CODEX_PLACEHOLDER_BRACES = (
    "some output\n\x1b[1m›\x1b[0m \x1b[2mImplement {feature}\x1b[0m\n"
)
IDLE_CODEX_PLACEHOLDER_VERB = (
    "output\n\x1b[1m›\x1b[0m \x1b[2mExplain this codebase\x1b[0m\n"
)
TYPING_CODEX_NONSUGGEST = "output\n› hello there\n"
IDLE_OPENCODE_BORDER = "┃ \n┃ \n╹▀▄▀▄▀▄▀  ctrl+p commands\n"
OPENCODE_NO_SIGNATURE = "only ordinary output here\n"


def _verdict(harness, pane, *, attached: bool = False) -> tn.BoundaryVerdict:
    return tn.classify(
        harness,
        attached=attached,
        before=pane,
        after=pane,
        before_ts=0.0,
        after_ts=0.5,
    )


def test_codex_idle_placeholder_braces_is_safe() -> None:
    v = _verdict("codex", IDLE_CODEX_PLACEHOLDER_BRACES)
    assert v.classification == "safe"
    assert v.composer_empty is True
    assert v.active_turn is False


def test_codex_idle_placeholder_verb_is_safe() -> None:
    v = _verdict("codex", IDLE_CODEX_PLACEHOLDER_VERB)
    assert v.classification == "safe"


def test_codex_nonsuggestion_nonempty_stays_unsafe() -> None:
    v = _verdict("codex", TYPING_CODEX_NONSUGGEST)
    assert v.classification == "unsafe"
    assert "composer_nonempty" in v.reason_codes


def test_codex_suggestion_wording_without_dim_style_stays_unsafe() -> None:
    v = _verdict("codex", "output\n› Review this PR\n")
    assert v.classification == "unsafe"
    assert "composer_nonempty" in v.reason_codes


def test_codex_busy_spinner_counterfixture_stays_unsafe() -> None:
    v = _verdict("codex", "running\n⠋ working on it\n")
    assert v.classification == "unsafe"
    assert "active_turn" in v.reason_codes


def test_codex_working_status_overrides_dim_idle_placeholder() -> None:
    pane = "• Working (1s)\n" + IDLE_CODEX_PLACEHOLDER_BRACES
    v = _verdict("codex", pane)
    assert v.classification == "unsafe"
    assert "active_turn" in v.reason_codes


def test_opencode_idle_border_and_rows_is_safe() -> None:
    v = _verdict("opencode", IDLE_OPENCODE_BORDER)
    assert v.classification == "safe"
    assert v.composer_empty is True


def test_opencode_without_idle_signature_is_unknown() -> None:
    v = _verdict("opencode", OPENCODE_NO_SIGNATURE)
    assert v.classification == "unknown"


def test_opencode_busy_streaming_counterfixture_is_unsafe() -> None:
    v = _verdict("opencode", "streaming\n⠹ synthesizing response\n")
    assert v.classification == "unsafe"
    assert "active_turn" in v.reason_codes


# --- Phase 5: prime_agent pane hardening (fail-closed) ---
#
# prime-agent's real pane layout has a trailing status bar below the composer,
# so the composer is never lines[-1]. These fixtures mirror that layout: the
# composer line sits above a blank line and a status bar line.

# A status bar line, matching prime-agent's real output.
_PRIME_STATUS = "\x1b[38;2;113;113;122m←\x1b[38;2;161;161;170m agents/resume\x1b[39m  Gemma4 12B QAT \xe2\x80\xa2 high   5.5k (4%)\n"
IDLE_PRIME = "result text\n>  \n" + _PRIME_STATUS
TYPING_PRIME = "result\n>  review this diff\n" + _PRIME_STATUS
# The muted suggestion placeholder is a truecolor dim, not SGR-2 dim.
PLACEHOLDER_PRIME = (
    "result\n\x1b[38;2;113;113;122m\x1b[48;2;26;26;31m"
    ">  Try \"refactor @<filepath>\"\x1b[39m\n" + _PRIME_STATUS
)
SPINNER_PRIME = "thinking\n⠋ working\n"


def test_prime_agent_tool_name_has_no_mcp_prefix() -> None:
    # D3: prime_agent tools are hc_*-namespaced by the extension, not mcp__hc__.
    assert tn.team_tool_name("prime_agent") == "hc_team_inbox"


def test_prime_agent_directive_limit_is_1000() -> None:
    assert tn.directive_char_limit("prime_agent") == 1000


def test_classify_safe_on_idle_prime_agent_pane() -> None:
    v = tn.classify(
        "prime_agent",
        attached=False,
        before=IDLE_PRIME,
        after=IDLE_PRIME,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "safe"
    assert v.composer_empty is True


def test_classify_unsafe_on_prime_agent_composer_nonempty() -> None:
    v = tn.classify(
        "prime_agent",
        attached=False,
        before=TYPING_PRIME,
        after=TYPING_PRIME,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "unsafe"
    assert "composer_nonempty" in v.reason_codes


def test_prime_agent_truecolor_placeholder_counts_as_empty() -> None:
    # The dim suggestion text must not read as real unsent input.
    v = tn.classify(
        "prime_agent",
        attached=False,
        before=PLACEHOLDER_PRIME,
        after=PLACEHOLDER_PRIME,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.composer_empty is True


def test_classify_unsafe_on_prime_agent_active_turn() -> None:
    v = tn.classify(
        "prime_agent",
        attached=False,
        before=SPINNER_PRIME,
        after=SPINNER_PRIME,
        before_ts=0.0,
        after_ts=0.5,
    )
    # spinner present -> active turn -> unsafe
    assert v.classification == "unsafe"


def test_prime_agent_composer_empty_rejects_bare_blockquote_gt() -> None:
    """A bare '>' in scrollback (e.g. a markdown blockquote) must fail closed.

    Regression: the old scanner prefix-matched any '>' line bottom-up and
    reported 'composer empty, safe to inject' for a blockquote mid-pane.
    """
    blockquote = "some output\n>\nmore? no\n"
    assert tn._detect_prime_agent_composer_empty(blockquote) is None


def test_prime_agent_composer_empty_rejects_shell_continuation_gt() -> None:
    """A bare '>' (no trailing space) from a shell continuation is not prime-agent's prompt."""
    continuation = "  foo \\\n>\n"
    assert tn._detect_prime_agent_composer_empty(continuation) is None


def test_prime_agent_composer_empty_requires_double_space_shape() -> None:
    """A lone '>' on the last line (no trailing space) is ambiguous -> None."""
    assert tn._detect_prime_agent_composer_empty("output\n>more\n") is None
    assert tn._detect_prime_agent_composer_empty("output\n>\n") is None


# Path to the captured real idle pane (helga, psmoke #11).
_REAL_IDLE_PANE = (
    Path(__file__).resolve().parent / "fixtures" / "prime_agent_idle_pane.txt"
)


def test_prime_agent_composer_empty_on_real_captured_idle_pane() -> None:
    """The detector must return True on a real captured idle pane.

    This is the assertion class this feature never had: synthetic fixtures
    encoded the author's assumptions, not the real pane layout. The captured
    pane has a trailing status bar below the composer, a leading space before
    the prompt, and a dim truecolor placeholder — all of which were wrong in
    the hand-written fixtures.
    """
    real = _REAL_IDLE_PANE.read_text(encoding="utf-8", errors="replace")
    assert tn._detect_prime_agent_composer_empty(real) is True


def test_prime_agent_classify_safe_on_real_idle_pane() -> None:
    """End-to-end: a real idle pane classifies as safe (composer empty)."""
    real = _REAL_IDLE_PANE.read_text(encoding="utf-8", errors="replace")
    v = tn.classify(
        "prime_agent",
        attached=False,
        before=real,
        after=real,
        before_ts=0.0,
        after_ts=0.5,
    )
    assert v.classification == "safe"
    assert v.composer_empty is True
