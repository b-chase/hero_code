from pathlib import Path
import signal
from types import SimpleNamespace

import pytest

from hero_code import convos, daemon
from hero_code.state import StateStore


def make_message(tmp_path: Path, *, urgent: bool) -> convos.Message:
    return convos.Message(
        convo_id="clive--darryl",
        msg_id=1,
        sender="darryl",
        recipient="clive",
        timestamp="2026-06-20T12:00:00Z",
        budget_remaining_after=9,
        body="status update",
        path=tmp_path / "1.md",
        urgent=urgent,
    )


def test_notify_submits_urgent_convo_notification(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    StateStore(tmp_path / "state").create("clive", "codex", tmp_path)
    calls = []

    monkeypatch.setattr(daemon.tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(
        daemon.convos,
        "list_convos_for",
        lambda recipient: [SimpleNamespace(peer="darryl", unread_count=1)],
    )
    monkeypatch.setattr(
        daemon.tmux,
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

    assert daemon._notify(make_message(tmp_path, urgent=True), tmp_path)

    assert calls[0][0:2] == ("deliver_text", "clive")
    assert "message from darryl" in calls[0][2]
    assert calls[0][3] is True


def test_opencode_notification_uses_native_mcp_tool_names() -> None:
    assert daemon._convo_tool_names("opencode") == (
        "hc_convo_read", "hc_convo_send"
    )


def test_stop_terminates_the_daemon_process_group(monkeypatch) -> None:
    states = iter([11704, None])
    calls = []
    monkeypatch.setattr(daemon, "is_running", lambda: next(states))
    monkeypatch.setattr(daemon.os, "getpgid", lambda pid: 11703)
    monkeypatch.setattr(
        daemon.os,
        "killpg",
        lambda pgid, sig: calls.append((pgid, sig)),
    )
    monkeypatch.setattr(daemon.time, "sleep", lambda seconds: None)

    assert daemon.stop()
    assert calls == [(11703, signal.SIGTERM)]


def test_daemon_grandchild_exits_instead_of_resuming_caller(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    forks = iter([0, 0])
    calls = []
    monkeypatch.setattr(daemon, "is_running", lambda: None)
    monkeypatch.setattr(daemon.os, "fork", lambda: next(forks))
    monkeypatch.setattr(daemon.os, "setsid", lambda: calls.append("setsid"))
    monkeypatch.setattr(daemon, "_redirect_stdio_to_logfile", lambda: calls.append("redirect"))
    monkeypatch.setattr(daemon, "run_loop", lambda: calls.append("run"))

    def exit_process(code):
        calls.append(("exit", code))
        raise SystemExit(code)

    monkeypatch.setattr(daemon.os, "_exit", exit_process)
    with pytest.raises(SystemExit) as stopped:
        daemon.start()
    assert stopped.value.code == 0
    assert calls == ["setsid", "redirect", "run", ("exit", 0)]


def test_notify_submits_legacy_nonurgent_convo_notification(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    StateStore(tmp_path / "state").create("clive", "codex", tmp_path)
    calls = []

    monkeypatch.setattr(daemon.tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(
        daemon.convos,
        "list_convos_for",
        lambda recipient: [SimpleNamespace(peer="darryl", unread_count=2)],
    )
    monkeypatch.setattr(
        daemon.tmux,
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

    assert daemon._notify(make_message(tmp_path, urgent=False), tmp_path)

    assert calls[0][0:2] == ("deliver_text", "clive")
    assert "(2 unread)" in calls[0][2]
    assert calls[0][3] is True


def test_claude_notification_recovers_raw_xml_tool_call_once(
    monkeypatch, tmp_path: Path
) -> None:
    session = StateStore(tmp_path / "state").create("kober", "claude", tmp_path)
    raw_call = """● court
  <invoke name="mcp__hc__convo_read">
  <parameter name="with_agent">noam</parameter>
  </invoke>
"""
    panes = iter(["❯ You have a message from noam", raw_call])
    times = iter([10.0, 12.0, 14.0])
    deliveries = []
    daemon._CLAUDE_TOOL_RECOVERY_WATCHES.clear()
    monkeypatch.setattr(daemon.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(
        daemon.tmux,
        "capture_pane",
        lambda *_args, **_kwargs: next(panes),
    )
    monkeypatch.setattr(
        daemon.tmux,
        "deliver_text",
        lambda target, text, press_enter=True: (
            deliveries.append((target.name, text, press_enter))
            or SimpleNamespace(
                sent=True,
                submit_key_sent=True,
                submitted_to_tui=True,
                submission_status="submitted_verified",
                retry_sent=False,
            )
        ),
    )

    daemon._arm_claude_tool_recovery(session)
    daemon._poll_claude_tool_recoveries()
    daemon._poll_claude_tool_recoveries()

    assert deliveries == [
        ("kober", daemon._CLAUDE_TOOL_RECOVERY_PROMPT, True)
    ]
    assert daemon._CLAUDE_TOOL_RECOVERY_WATCHES == {}


def test_tick_retries_failed_delivery_without_duplicate_transcript(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    convos.create_convo("darryl", "clive")
    msg = convos.write_message("darryl", "clive", "important update")
    attempts = []
    outcomes = iter([False, True])
    monkeypatch.setattr(
        daemon,
        "_notify",
        lambda notification, root: attempts.append(notification.timestamp) or next(outcomes),
    )
    monkeypatch.setattr(daemon, "NOTIFICATION_RETRY_DELAY_S", 0)

    cursors: dict[str, str] = {}
    retries: dict[tuple[str, str], float] = {}
    daemon._tick(cursors, retries)
    daemon._tick(cursors, retries)

    root = convos.convo_dir("darryl", "clive")
    assert attempts == [msg.timestamp, msg.timestamp]
    assert root.joinpath("transcript.log").read_text().count(msg.timestamp) == 1
    assert convos.notification_deliveries("darryl", "clive") == {msg.timestamp}


def test_tick_skips_malformed_message_and_delivers_later_valid_message(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    convos.create_convo("alecto", "ally")
    messages = convos.convo_dir("alecto", "ally") / "messages"
    (messages / "2026-08-09T204600.000000Z-alecto.md").write_text(
        "---\nfrom: alecto\nto: ally\n---\nhand-written message\n"
    )
    valid = convos.write_message("alecto", "ally", "valid tool message")
    delivered = []
    monkeypatch.setattr(
        daemon,
        "_notify",
        lambda message, root: delivered.append(message.msg_id) or True,
    )

    daemon._tick({}, {})

    assert delivered == [valid.msg_id]
    assert [message.msg_id for message in convos.list_messages("alecto", "ally")] == [
        valid.msg_id
    ]
    assert convos.list_convos_for("ally")[0].message_count == 1
    assert "skipping malformed" in capsys.readouterr().out


def test_tick_continues_after_one_notification_failure(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    convos.create_convo("darryl", "clive")
    convos.create_convo("edgar", "vera")
    first = convos.write_message("darryl", "clive", "first")
    second = convos.write_message("edgar", "vera", "second")
    attempted = []

    def notify(msg, root):
        attempted.append(msg.convo_id)
        return msg.convo_id == second.convo_id

    monkeypatch.setattr(daemon, "_notify", notify)

    daemon._tick({}, {})

    assert attempted == [first.convo_id, second.convo_id]
    assert convos.notification_deliveries("darryl", "clive") == set()
    assert convos.notification_deliveries("edgar", "vera") == {second.timestamp}


def test_notification_ledger_seeds_legacy_transcript(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    convos.create_convo("darryl", "clive")
    msg = convos.write_message("darryl", "clive", "already seen")
    root = convos.convo_dir("darryl", "clive")
    root.joinpath("transcript.log").write_text(f"{msg.timestamp}  darryl → clive\n")

    assert convos.notification_deliveries("darryl", "clive") == {msg.timestamp}


def test_tick_after_upgrade_delivers_messages_beyond_legacy_transcript(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    convos.create_convo("darryl", "clive")
    first = convos.write_message("darryl", "clive", "already transcripted")
    second = convos.write_message("clive", "darryl", "needs delivery")
    root = convos.convo_dir("darryl", "clive")
    root.joinpath("transcript.log").write_text(f"{first.timestamp}  darryl → clive\n")
    delivered = []
    monkeypatch.setattr(
        daemon,
        "_notify",
        lambda msg, root: delivered.append(msg.timestamp) or True,
    )

    daemon._tick({"clive--darryl": first.timestamp}, {})

    assert delivered == [second.timestamp]
    assert convos.notification_deliveries("darryl", "clive") == {
        first.timestamp,
        second.timestamp,
    }
