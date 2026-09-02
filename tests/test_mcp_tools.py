from pathlib import Path
from types import SimpleNamespace

import pytest

from hero_code import mcp_server
from hero_code.state import StateStore


def _track_caller(monkeypatch, store: StateStore, name: str = "alice"):
    session = store.get_optional(name) or store.create(name, "codex", store.root.parent)
    monkeypatch.setenv("HC_AGENT_NAME", session.name)
    monkeypatch.setenv("HC_AGENT_NUMBER", str(session.number))
    monkeypatch.setenv("HC_TMUX_SESSION", session.tmux_session)
    return session


def test_session_payload_uses_state(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    store.update_status("dave", "Working: review current changes → report findings")

    monkeypatch.setattr(mcp_server.tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(mcp_server.tmux, "status", lambda session: type("S", (), {"label": "running"})())

    payload = mcp_server.session_payload()

    assert payload[0]["name"] == "dave"
    assert payload[0]["focus"] == "Working: review current changes → report findings"
    assert payload[0]["tmux_state"] == "running"
    assert payload[0]["family_id"] == ""
    assert payload[0]["parent_session"] == ""
    assert payload[0]["ephemeral"] is False


def test_list_hc_agents_is_compact_by_default(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    _track_caller(monkeypatch, store, "dave")
    monkeypatch.setattr(mcp_server.tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(
        mcp_server.tmux,
        "status",
        lambda session: type("S", (), {"label": "running"})(),
    )

    compact = mcp_server.list_hc_agents()
    detailed = mcp_server.list_hc_agents(details=True)

    assert compact[0]["name"] == "dave"
    assert "created_at" not in compact[0]
    assert "tmux_session" not in compact[0]
    assert detailed[0]["created_at"]
    assert detailed[0]["tmux_session"].endswith("_dave")


def test_message_hc_agent_sends_text_then_submits(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "alice")
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    _track_caller(monkeypatch, store)
    calls = []

    monkeypatch.setattr(
        mcp_server.tmux,
        "deliver_text",
        lambda session, message, press_enter=True: (
            calls.append(("deliver_text", session.name, message, press_enter))
            or SimpleNamespace(
                sent=True,
                submit_key_sent=True,
                submitted_to_tui=True,
                submission_status="submitted_no_stuck_paste",
                retry_sent=False,
            )
        ),
    )

    payload = mcp_server.message_hc_agent("dave", "hello", press_enter=True)

    assert payload["sent"] is True
    assert payload["submitted_to_tui"] is True
    assert calls == [
        ("deliver_text", "dave", "Message from alice:\nhello", True),
    ]
    delivery_log = tmp_path / "state" / "message_delivery.log"
    assert "hello" not in delivery_log.read_text()
    assert delivery_log.stat().st_mode & 0o777 == 0o600


def test_message_hc_agent_can_send_without_submit(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "alice")
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    _track_caller(monkeypatch, store)
    calls = []

    monkeypatch.setattr(
        mcp_server.tmux,
        "deliver_text",
        lambda session, message, press_enter=True: (
            calls.append(("deliver_text", session.name, message, press_enter))
            or SimpleNamespace(
                sent=True,
                submit_key_sent=False,
                submitted_to_tui=False,
                submission_status="text_injected",
                retry_sent=False,
            )
        ),
    )

    payload = mcp_server.message_hc_agent("dave", "draft", press_enter=False)

    assert payload["press_enter"] is False
    assert payload["submitted_to_tui"] is False
    assert calls == [
        ("deliver_text", "dave", "Message from alice:\ndraft", False),
    ]


def test_direct_delivery_rejects_oversized_inline_payload(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    StateStore(tmp_path / "state").create("dave", "codex", tmp_path)
    monkeypatch.setattr(
        mcp_server.tmux,
        "deliver_text",
        lambda *args, **kwargs: pytest.fail("oversized payload reached tmux"),
    )

    with pytest.raises(mcp_server.convos.ConvoError, match="searchable repository Markdown"):
        mcp_server.message_hc_agent(
            "dave",
            "x" * (mcp_server.convos.MAX_INLINE_MESSAGE_CHARS + 1),
        )


def test_message_hc_agent_accepts_explicit_recipient_alias(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "clive")
    store = StateStore(tmp_path / "state")
    store.create("clive", "antigravity", tmp_path)
    store.create("edgar", "codex", tmp_path)
    calls = []

    monkeypatch.setattr(
        mcp_server.tmux,
        "deliver_text",
        lambda session, message, press_enter=True: (
            calls.append(("deliver_text", session.name, message, press_enter))
            or SimpleNamespace(
                sent=True,
                submit_key_sent=True,
                submitted_to_tui=True,
                submission_status="submitted_no_stuck_paste",
                retry_sent=False,
            )
        ),
    )

    payload = mcp_server.message_hc_agent(
        message="please review",
        recipient="edgar",
    )

    assert payload["name"] == "edgar"
    assert calls == [
        ("deliver_text", "edgar", "Message from clive:\nplease review", True),
    ]


def test_message_hc_agent_rejects_conflicting_aliases(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "clive")
    store = StateStore(tmp_path / "state")
    store.create("clive", "antigravity", tmp_path)
    store.create("edgar", "codex", tmp_path)

    with pytest.raises(ValueError, match="conflicting target fields"):
        mcp_server.message_hc_agent(
            identifier="clive",
            target_agent="edgar",
            message="please review",
        )


def test_message_hc_agent_rejects_self_delivery(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "clive")
    store = StateStore(tmp_path / "state")
    store.create("clive", "antigravity", tmp_path)

    monkeypatch.setattr(
        mcp_server.tmux,
        "send_text",
        lambda *args, **kwargs: pytest.fail("self-delivery reached tmux"),
    )

    with pytest.raises(ValueError, match="refuses to inject"):
        mcp_server.message_hc_agent(
            identifier="clive",
            message="this must not enter my composer",
        )


def test_handoff_sends_text_then_submits(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    _track_caller(monkeypatch, store)
    calls = []

    monkeypatch.setattr(
        mcp_server.tmux,
        "deliver_text",
        lambda session, message, press_enter=True: (
            calls.append(("deliver_text", session.name, message, press_enter))
            or SimpleNamespace(
                sent=True,
                submit_key_sent=True,
                submitted_to_tui=True,
                submission_status="submitted_no_stuck_paste",
                retry_sent=False,
            )
        ),
    )

    payload = mcp_server.handoff("dave", "please continue")

    assert payload["sent"] is True
    assert payload["submitted_to_tui"] is True
    assert payload["focus"] == "Handoff received: review instructions and update focus."
    assert calls == [
        ("deliver_text", "dave", "please continue", True),
    ]


def test_handoff_rejects_self_delivery(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "clive")
    store = StateStore(tmp_path / "state")
    store.create("clive", "antigravity", tmp_path)

    with pytest.raises(ValueError, match="rejects handoffs|refuses to inject"):
        mcp_server.handoff(identifier="clive", message="do not send")


def test_oversized_codex_handoff_does_not_update_focus(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    _track_caller(monkeypatch, store)
    original_focus = store.resolve("dave").status
    monkeypatch.setattr(
        mcp_server.tmux,
        "deliver_text",
        lambda *args, **kwargs: pytest.fail("oversized handoff reached delivery"),
    )

    with pytest.raises(
        mcp_server.tmux.TmuxError,
        match=r"safe direct-message limit is 1000",
    ):
        mcp_server.handoff("dave", "x" * 1001)

    assert StateStore(tmp_path / "state").resolve("dave").status == original_focus


def test_start_local_helper_agent_reuses_existing(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    _track_caller(monkeypatch, store, "caller")
    session = store.create(
        "local-helper",
        "hermes",
        tmp_path,
        local_model="llamacpp/gemma4:e4b",
        local_agent=str(tmp_path / "hermes"),
    )

    monkeypatch.setattr(mcp_server.tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(mcp_server.tmux, "status", lambda session: type("S", (), {"label": "running"})())

    payload = mcp_server.start_local_helper_agent()

    assert payload["created"] is False
    assert payload["name"] == session.name
    assert payload["harness"] == "hermes"
    assert payload["local_brain_alias"] == "gemma4:e4b-pi-helper"


def test_start_local_helper_agent_creates_session(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    _track_caller(monkeypatch, StateStore(tmp_path / "state"), "caller")

    monkeypatch.setattr(
        mcp_server,
        "load_config",
        lambda: SimpleNamespace(local_helper_alias="gemma4:e4b-pi-helper"),
    )
    monkeypatch.setattr(
        mcp_server,
        "resolve_local_target",
        lambda config, requested_alias, **kwargs: (
            "hermes",
            "llamacpp/gemma4:e4b",
            str(tmp_path / "hermes"),
        ),
    )

    def fake_create_agent(**kwargs):
        return kwargs["store"].create(
            kwargs["name"],
            kwargs["harness"],
            kwargs["directory"],
            kwargs["local_model"],
            kwargs["local_agent"],
            family=kwargs["family"],
            ephemeral=kwargs["ephemeral"],
        )

    monkeypatch.setattr(mcp_server, "create_agent", fake_create_agent)
    monkeypatch.setattr(mcp_server.tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(mcp_server.tmux, "status", lambda session: type("S", (), {"label": "running"})())

    payload = mcp_server.start_local_helper_agent(
        name="helper-a",
        prompt="summarize the matrix",
        directory=str(tmp_path),
    )

    assert payload["created"] is True
    assert payload["name"] == "helper-a"
    assert payload["harness"] == "hermes"
    assert payload["local_brain_alias"] == "gemma4:e4b-pi-helper"


def test_peek_hc_agent_returns_pane_tail_read_only(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    _track_caller(monkeypatch, store, "dave")
    captured = []

    def fake_capture(session, lines=30):
        captured.append((session.name, lines))
        return "$ waiting at prompt"

    monkeypatch.setattr(mcp_server.tmux, "capture_pane", fake_capture)
    monkeypatch.setattr(
        mcp_server.tmux,
        "send_text",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("peek must not send")),
    )

    payload = mcp_server.peek_hc_agent("dave", lines=10)

    assert captured == [("dave", 10)]
    assert payload["name"] == "dave"
    assert payload["pane_tail"] == "$ waiting at prompt"

    with pytest.raises(ValueError, match="between 1 and 100"):
        mcp_server.peek_hc_agent("dave", lines=101)


def test_identity_tools_can_only_mutate_callers_own_name(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "dave")
    monkeypatch.setenv("HC_AGENT_HARNESS", "codex")
    monkeypatch.setenv("HC_AGENT_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("HC_AGENT_RESUME_ID", "session-one")
    store = StateStore(tmp_path / "state")
    _track_caller(monkeypatch, store, "dave")

    remembered = mcp_server.identity_remember("role", "Owns Hero Code continuity")
    capsule = mcp_server.identity_checkpoint(
        "Finish and verify the continuity implementation.",
        decisions=["Keep raw snapshots separate from curated state."],
        next_step="Run the complete test suite.",
    )
    context = mcp_server.identity_context()

    assert remembered["facts"] == {"role": "Owns Hero Code continuity"}
    assert capsule["session_id"] == "session-one"
    assert context["name"] == "dave"
    assert context["profile"]["role"] == "Owns Hero Code continuity"


# --- Chunk 2a: caller-identity seam ---


def test_whoami_reflects_swapped_caller(monkeypatch, tmp_path: Path) -> None:
    """The active Caller resolver is swappable via a contextvar.

    Sets a fake Caller, calls whoami, and asserts the return matches — proving
    identity resolution is no longer read directly from os.environ. Written
    BEFORE the implementation exists; fails until caller.py lands.
    """
    from contextvars import copy_context
    from hero_code import caller

    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    session = StateStore(tmp_path / "state").create("chunk2-tester", "codex", tmp_path)
    fake = caller.Caller(
        name="chunk2-tester",
        number=str(session.number),
        harness="codex",
        directory="/tmp/ws",
        tmux_session=session.tmux_session,
        spawned_by="helga",
        family_id="",
        parent_session="",
        ephemeral=False,
        resume_id="resume-abc",
        context_lineage_id="lineage-xyz",
        team_project_id="proj-1",
        team_credential_file="/run/hc/team/tester.cred",
    )

    class _FakeResolver:
        def resolve(self) -> caller.Caller:
            return fake

    token = caller.set_caller(_FakeResolver())
    try:
        result = mcp_server.whoami()
    finally:
        caller.reset_caller(token)

    assert result["name"] == "chunk2-tester"
    assert result["number"] == str(session.number)
    assert result["spawned_by"] == "helga"
    assert result["ephemeral"] is False


def test_whoami_defaults_to_env_caller(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without a swap, whoami resolves from env via EnvCaller (unchanged behavior)."""
    monkeypatch.setenv("HC_AGENT_NAME", "dave")
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    session = StateStore(tmp_path / "state").create("dave", "codex", tmp_path)
    monkeypatch.setenv("HC_AGENT_NUMBER", str(session.number))
    monkeypatch.setenv("HC_TMUX_SESSION", session.tmux_session)
    monkeypatch.delenv("HC_SPAWNER_NAME", raising=False)
    monkeypatch.delenv("HC_AGENT_FAMILY_ID", raising=False)
    monkeypatch.delenv("HC_AGENT_PARENT_SESSION", raising=False)
    monkeypatch.delenv("HC_AGENT_EPHEMERAL", raising=False)
    result = mcp_server.whoami()
    assert result["name"] == "dave"
    assert result["number"] == str(session.number)


def test_session_tools_reject_anonymous_and_untracked_callers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    StateStore(tmp_path / "state").create("dave", "codex", tmp_path)
    monkeypatch.delenv("HC_AGENT_NAME", raising=False)

    with pytest.raises(RuntimeError, match="HC-launched agent"):
        mcp_server.list_hc_agents()

    monkeypatch.setenv("HC_AGENT_NAME", "not-tracked")
    with pytest.raises(RuntimeError, match="not a tracked HC session"):
        mcp_server.peek_hc_agent("dave")

    monkeypatch.setenv("HC_AGENT_NAME", "dave")
    monkeypatch.setenv("HC_AGENT_NUMBER", "999")
    with pytest.raises(RuntimeError, match="does not match"):
        mcp_server.update_hc_focus("dave", "State: privacy check active → reject mismatch")
