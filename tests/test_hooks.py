import io
import json

from hero_code import hooks, identity
from hero_code.state import StateStore


def test_session_start_includes_focus_byline_policy(monkeypatch, capsys) -> None:
    monkeypatch.setenv("HC_AGENT_NAME", "dave")
    monkeypatch.setenv("HC_AGENT_NUMBER", "2")
    monkeypatch.setenv("HC_AGENT_HARNESS", "codex")
    monkeypatch.setenv("HC_AGENT_DIRECTORY", "/tmp/project")

    assert hooks.session_start_main() == 0
    output = capsys.readouterr().out
    assert "mcp__hc__update_hc_focus" in output
    assert "24–160 characters" in output


def test_session_start_is_silent_outside_hc(monkeypatch, capsys) -> None:
    monkeypatch.delenv("HC_AGENT_NAME", raising=False)

    assert hooks.session_start_main() == 0
    assert capsys.readouterr().out == ""


def test_post_compact_saves_raw_snapshot_without_overwriting_capsule(
    monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "dave")
    monkeypatch.setenv("HC_AGENT_HARNESS", "claude")
    monkeypatch.setenv("HC_AGENT_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {
                    "compact_summary": "Harness-generated compact summary.",
                    "session_id": "session-one",
                    "trigger": "manual",
                }
            )
        ),
    )
    identity.checkpoint("dave", objective="Curated agent-owned objective.")

    assert hooks.post_compact_main() == 0
    assert capsys.readouterr().out == ""
    assert identity.load_capsule("dave")["objective"] == "Curated agent-owned objective."
    assert identity.latest_snapshot("dave")["summary"] == "Harness-generated compact summary."


def test_session_start_injects_snapshot_only_across_gap(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "dave")
    monkeypatch.setenv("HC_AGENT_NUMBER", "2")
    monkeypatch.setenv("HC_AGENT_HARNESS", "claude")
    monkeypatch.setenv("HC_AGENT_DIRECTORY", str(tmp_path))
    identity.remember("dave", "role", "Continuity owner")
    identity.save_raw_snapshot(
        "dave",
        compact_summary="Recover this raw summary only after a continuity gap.",
        session_id="old-session",
        harness="codex",
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "new-session"})))

    hooks.session_start_main()

    output = capsys.readouterr().out
    assert "role: Continuity owner" in output
    assert "Recover this raw summary" in output
    assert "advisory" in output


def test_session_start_bounds_automatic_identity_context(
    monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "dave")
    monkeypatch.setenv("HC_AGENT_NUMBER", "2")
    monkeypatch.setenv("HC_AGENT_HARNESS", "claude")
    monkeypatch.setenv("HC_AGENT_DIRECTORY", str(tmp_path))
    for index in range(identity.MAX_FACTS - 1):
        identity.remember("dave", f"fact_{index}", "x" * 250)
    identity.checkpoint(
        "dave",
        objective="o" * identity.MAX_OBJECTIVE_LENGTH,
        decisions=["d" * identity.MAX_DECISION_LENGTH] * identity.MAX_DECISIONS,
        next_step="n" * identity.MAX_NEXT_LENGTH,
        blocker="b" * identity.MAX_BLOCKER_LENGTH,
    )

    hooks.session_start_main()

    output = capsys.readouterr().out
    assert "more facts" in output
    assert "identity_context" in output
    assert len(output) < 5000


def test_gemini_session_start_uses_json_protocol_and_gemini_tool_names(
    monkeypatch, capsys
) -> None:
    monkeypatch.setenv("HC_AGENT_NAME", "dave")
    monkeypatch.setenv("HC_AGENT_NUMBER", "2")
    monkeypatch.setenv("HC_AGENT_HARNESS", "gemini")
    monkeypatch.setenv("HC_AGENT_DIRECTORY", "/tmp/project")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"source": "resume"})))

    assert hooks.gemini_session_start_main() == 0

    output = json.loads(capsys.readouterr().out)
    context = output["hookSpecificOutput"]["additionalContext"]
    assert "mcp_hc_update_hc_focus" in context
    assert "mcp__hc__update_hc_focus" not in context


def test_gemini_precompress_saves_visible_text_only(monkeypatch, tmp_path, capsys) -> None:
    gemini_home = tmp_path / "gemini-home"
    transcript = gemini_home / "tmp" / "project" / "chats" / "session-test.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        "\n".join(
            json.dumps(record)
            for record in [
                {"type": "user", "content": [{"text": "Keep this request."}]},
                {"type": "gemini", "content": [{"text": "Keep this answer."}], "thoughts": [{"description": "SECRET THOUGHT"}]},
                {"type": "tool", "content": [{"text": "SECRET TOOL PAYLOAD"}]},
            ]
        ) + "\n"
    )
    monkeypatch.setenv("GEMINI_CLI_HOME", str(gemini_home))
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "dave")
    monkeypatch.setenv("HC_AGENT_HARNESS", "gemini")
    monkeypatch.setenv("HC_AGENT_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(json.dumps({"transcript_path": str(transcript), "session_id": "abc"})),
    )

    assert hooks.gemini_precompress_main() == 0
    assert json.loads(capsys.readouterr().out)["suppressOutput"] is True
    summary = identity.latest_snapshot("dave")["summary"]
    assert "Keep this request." in summary
    assert "Keep this answer." in summary
    assert "SECRET THOUGHT" not in summary
    assert "SECRET TOOL PAYLOAD" not in summary


def test_gemini_recovery_extract_is_bounded_and_uses_recent_messages(
    monkeypatch, tmp_path
) -> None:
    gemini_home = tmp_path / "gemini-home"
    transcript = gemini_home / "tmp" / "project" / "chats" / "session-test.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {"type": "user", "content": [{"text": f"message-{index}-" + "x" * 1000}]}
        for index in range(20)
    ]
    transcript.write_text("".join(json.dumps(record) + "\n" for record in records))
    monkeypatch.setenv("GEMINI_CLI_HOME", str(gemini_home))

    extract = hooks._gemini_recovery_extract(str(transcript))

    assert len(extract) <= 12 * 1024
    assert "message-19-" in extract
    assert "message-0-" not in extract


def test_antigravity_injects_once_per_process_conversation(
    monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HC_AGENT_NAME", "clive")
    monkeypatch.setenv("HC_AGENT_NUMBER", "3")
    monkeypatch.setenv("HC_AGENT_HARNESS", "antigravity")
    monkeypatch.setenv("HC_AGENT_DIRECTORY", str(tmp_path))
    monkeypatch.setattr("hero_code.hooks.os.getppid", lambda: 1234)
    payload = {
        "invocationNum": 7,
        "conversationId": "conversation-one",
        "workspacePaths": [str(tmp_path)],
    }

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert hooks.antigravity_pre_invocation_main() == 0
    first = json.loads(capsys.readouterr().out)
    assert "hc agent **clive**" in first["injectSteps"][0]["ephemeralMessage"]

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert hooks.antigravity_pre_invocation_main() == 0
    assert json.loads(capsys.readouterr().out) == {}


def test_opencode_hook_binds_session_and_returns_native_tool_context(
    monkeypatch, tmp_path, capsys
) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("HC_STATE_HOME", str(state))
    monkeypatch.setenv("HC_AGENT_NAME", "dave")
    monkeypatch.setenv("HC_AGENT_NUMBER", "2")
    monkeypatch.setenv("HC_AGENT_HARNESS", "opencode")
    monkeypatch.setenv("HC_AGENT_DIRECTORY", str(tmp_path))
    StateStore(state).create("dave", "opencode", tmp_path)
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(json.dumps({"session_id": "ses_dave", "directory": str(tmp_path)})),
    )

    assert hooks.opencode_hook_main() == 0

    payload = json.loads(capsys.readouterr().out)
    assert "hc_update_hc_focus" in payload["context"]
    assert StateStore(state).resolve("dave").resume_id == "ses_dave"
