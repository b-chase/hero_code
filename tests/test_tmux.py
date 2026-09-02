from pathlib import Path
import subprocess

import pytest

from hero_code.models import Session
from hero_code import tmux


def make_session(tmp_path: Path, *, harness: str = "codex") -> Session:
    return Session(
        number=1,
        name="dave",
        harness=harness,
        directory=str(tmp_path),
        tmux_session="hc_1_dave",
    )


def test_tmux_config_binds_b_to_previous_hc_session(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(tmux.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(tmux.shutil, "which", lambda command: "/opt/hc/bin/hc")
    monkeypatch.setattr(
        tmux,
        "run_tmux",
        lambda args, check=True: type(
            "Result", (), {"returncode": 0, "stdout": ""}
        )(),
    )

    snippet = tmux.install_tmux_config()

    config = snippet.read_text()
    assert "new-window -n hc-command-center '/opt/hc/bin/hc cc'" in config
    assert "bind-key b switch-client -l\n" in config
    assert "unbind-key -n -q C-t\n" in config
    assert "bind-key -n C-S-t split-window" in config
    assert "bind-key -n M-t split-window" in config
    assert "bind-key T split-window" in config


def test_agent_pane_target_uses_recorded_pane_even_when_another_is_active(
    monkeypatch, tmp_path: Path
) -> None:
    output = (
        "%41\t1\t%41\tenv HC_TMUX_SESSION=hc_1_dave codex\n"
        "%42\t\t%41\t/bin/bash\n"
    )
    monkeypatch.setattr(
        tmux,
        "run_tmux",
        lambda args, check=True: type(
            "Result", (), {"returncode": 0, "stdout": output}
        )(),
    )

    assert tmux._agent_pane_target(make_session(tmp_path)) == "%41"


def test_agent_pane_target_migrates_the_original_agent_pane(
    monkeypatch, tmp_path: Path
) -> None:
    calls = []
    output = (
        "%41\t\t\tenv HC_TMUX_SESSION=hc_1_dave codex\n"
        "%42\t\t\t/bin/bash\n"
    )

    def fake_run_tmux(args, check=True):
        calls.append(args)
        return type("Result", (), {"returncode": 0, "stdout": output})()

    monkeypatch.setattr(tmux, "run_tmux", fake_run_tmux)

    assert tmux._agent_pane_target(make_session(tmp_path)) == "%41"
    assert calls[1:] == [
        ["set-option", "-t", "hc_1_dave", "@hero_code_agent_pane_id", "%41"],
        ["set-option", "-p", "-t", "%41", "@hero_code_agent_pane", "1"],
    ]


def test_agent_pane_target_fails_closed_if_recorded_pane_exited(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        tmux,
        "run_tmux",
        lambda args, check=True: type(
            "Result", (), {"returncode": 0, "stdout": "%42\t\t%41\t/bin/bash\n"}
        )(),
    )

    with pytest.raises(tmux.TmuxError, match="refusing to target another pane"):
        tmux._agent_pane_target(make_session(tmp_path))


def test_run_tmux_includes_stderr_in_raised_error(monkeypatch) -> None:
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(
            1,
            ["tmux", "new-session"],
            stderr="duplicate session: hc_2_dave\n",
        )

    monkeypatch.setattr(tmux.subprocess, "run", fail)

    with pytest.raises(tmux.TmuxError, match="duplicate session: hc_2_dave"):
        tmux.run_tmux(["new-session", "-s", "hc_2_dave"])


def test_run_tmux_bounds_a_stalled_client(monkeypatch) -> None:
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(tmux.subprocess, "run", timeout)

    with pytest.raises(tmux.TmuxError, match=r"timed out after 5s"):
        tmux.run_tmux(["send-keys", "-t", "hc_3_clive", "Enter"])


def test_create_session_rejects_a_pane_that_exits_immediately(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(tmux, "has_session", lambda name: False)
    monkeypatch.setattr(
        tmux,
        "run_tmux",
        lambda args, check=True: type("Result", (), {"returncode": 0, "stdout": ""})(),
    )

    with pytest.raises(tmux.TmuxError, match="exited during startup"):
        tmux.create_session(make_session(tmp_path), "exit 1")


def test_send_text_pastes_literal_buffer_then_submits(
    monkeypatch,
    tmp_path: Path,
) -> None:
    calls = []

    def fake_run_tmux(args, check=True):
        calls.append(args)
        return type("Result", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(tmux, "run_tmux", fake_run_tmux)
    monkeypatch.setattr(tmux, "_agent_pane_target", lambda session: "%41")
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: calls.append(["sleep", seconds]))

    tmux.send_text(make_session(tmp_path, harness="opencode"), "C-c Enter hello", enter=True)

    assert calls[0] == ["send-keys", "-l", "-t", "%41", "--", "C-c Enter hello"]
    assert calls[1] == ["sleep", tmux._POST_PASTE_ENTER_DELAY_S]
    assert calls[2] == ["send-keys", "-t", "%41", "Enter"]


def test_send_text_to_pi_types_literal_text_then_separate_enter(
    monkeypatch,
    tmp_path: Path,
) -> None:
    calls = []
    session = make_session(tmp_path, harness="pi")

    def fake_run_tmux(args, check=True):
        calls.append(args)
        return type("Result", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(tmux, "run_tmux", fake_run_tmux)
    monkeypatch.setattr(tmux, "_agent_pane_target", lambda session: "%41")
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: calls.append(["sleep", seconds]))

    tmux.send_text(session, "message_hc_agent(...)", enter=True)

    assert calls[0] == [
        "send-keys",
        "-l",
        "-t",
        "%41",
        "--",
        "message_hc_agent(...)",
    ]
    assert calls[1] == ["sleep", tmux._POST_PASTE_ENTER_DELAY_S]
    assert calls[2] == ["send-keys", "-t", "%41", "Enter"]


def test_send_text_to_claude_types_literal_text_then_separate_enter(
    monkeypatch,
    tmp_path: Path,
) -> None:
    calls = []
    session = make_session(tmp_path, harness="claude")

    def fake_run_tmux(args, check=True):
        calls.append(args)
        return type("Result", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(tmux, "run_tmux", fake_run_tmux)
    monkeypatch.setattr(tmux, "_agent_pane_target", lambda session: "%41")
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: calls.append(["sleep", seconds]))

    tmux.send_text(session, "message_hc_agent(...)", enter=True)

    assert calls[0] == [
        "send-keys",
        "-l",
        "-t",
        "%41",
        "--",
        "message_hc_agent(...)",
    ]
    assert calls[1] == ["sleep", tmux._POST_PASTE_ENTER_DELAY_S]
    assert calls[2] == ["send-keys", "-t", "%41", "Enter"]


def test_send_text_to_codex_types_literal_text_then_separate_enter(
    monkeypatch,
    tmp_path: Path,
) -> None:
    calls = []
    session = make_session(tmp_path, harness="codex")

    def fake_run_tmux(args, check=True):
        calls.append(args)
        return type("Result", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(tmux, "run_tmux", fake_run_tmux)
    monkeypatch.setattr(tmux, "_agent_pane_target", lambda session: "%41")
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: calls.append(["sleep", seconds]))

    tmux.send_text(session, "long\nmultiline handoff", enter=True)

    assert calls == [
        ["send-keys", "-l", "-t", "%41", "--", "long\nmultiline handoff"],
        ["sleep", tmux._POST_PASTE_ENTER_DELAY_S],
        ["send-keys", "-t", "%41", "Enter"],
    ]


def test_deliver_text_retries_a_codex_paste_chip(monkeypatch, tmp_path: Path) -> None:
    session = make_session(tmp_path, harness="codex")
    message = "x" * 1000
    panes = iter(
        [
            "› Implement {feature}",
            "› [Pasted Content 1000 chars]",
            "› [Pasted Content 1000 chars]",
            "• Working (1s)\n\n› Implement {feature}",
        ]
    )
    calls = []
    monkeypatch.setattr(tmux, "capture_pane", lambda session, lines=20: next(panes))
    monkeypatch.setattr(
        tmux,
        "send_text",
        lambda session, text, enter=False: calls.append(("send", text, enter)),
    )
    monkeypatch.setattr(
        tmux,
        "submit_prompt",
        lambda session: calls.append(("enter", session.name)),
    )
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("HC_DELIVERY_LOCK_HOME", str(tmp_path / "locks"))

    result = tmux.deliver_text(session, message)

    assert result.submitted_to_tui is True
    assert result.submission_status == "submitted_after_retry"
    assert result.retry_sent is True
    assert calls == [
        ("send", message, False),
        ("enter", "dave"),
        ("enter", "dave"),
    ]


def test_deliver_text_rejects_oversized_codex_before_touching_pane(
    monkeypatch, tmp_path: Path
) -> None:
    session = make_session(tmp_path, harness="codex")
    monkeypatch.setattr(
        tmux,
        "capture_pane",
        lambda *args, **kwargs: pytest.fail("oversized payload inspected the pane"),
    )
    monkeypatch.setattr(
        tmux,
        "send_text",
        lambda *args, **kwargs: pytest.fail("oversized payload reached the pane"),
    )

    with pytest.raises(
        tmux.TmuxError,
        match=r"refusing to inject 1001 characters.*safe direct-message limit is 1000",
    ):
        tmux.deliver_text(session, "x" * 1001)


def test_deliver_text_retries_short_text_left_in_composer(
    monkeypatch, tmp_path: Path
) -> None:
    session = make_session(tmp_path, harness="claude")
    message = "You have a message from edgar (1 unread)."
    panes = iter(
        [
            "❯",
            f"❯ {message}",
            f"❯ {message}",
            "✻ Working…\n\n❯",
        ]
    )
    calls = []
    monkeypatch.setattr(tmux, "capture_pane", lambda session, lines=20: next(panes))
    monkeypatch.setattr(tmux, "send_text", lambda session, text, enter=False: None)
    monkeypatch.setattr(
        tmux,
        "submit_prompt",
        lambda session: calls.append(("enter", session.name)),
    )
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("HC_DELIVERY_LOCK_HOME", str(tmp_path / "locks"))

    result = tmux.deliver_text(session, message)

    assert result.submitted_to_tui is True
    assert result.submission_status == "submitted_after_retry"
    assert calls == [("enter", "dave"), ("enter", "dave")]


def test_deliver_text_reports_a_paste_that_remains_stuck(
    monkeypatch, tmp_path: Path
) -> None:
    session = make_session(tmp_path, harness="codex")
    panes = iter(
        [
            "› Implement {feature}",
            "› [Pasted Content 1000 chars]",
            "› [Pasted Content 1000 chars]",
            "› [Pasted Content 1000 chars]",
        ]
    )
    monkeypatch.setattr(tmux, "capture_pane", lambda session, lines=20: next(panes))
    monkeypatch.setattr(tmux, "send_text", lambda session, text, enter=False: None)
    monkeypatch.setattr(tmux, "submit_prompt", lambda session: None)
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("HC_DELIVERY_LOCK_HOME", str(tmp_path / "locks"))

    result = tmux.deliver_text(session, "x" * 1000)

    assert result.sent is True
    assert result.submitted_to_tui is False
    assert result.submission_status == "stuck_in_composer"
    assert result.retry_sent is True


def test_deliver_text_refuses_to_concatenate_with_existing_paste(
    monkeypatch, tmp_path: Path
) -> None:
    session = make_session(tmp_path, harness="claude")
    monkeypatch.setattr(
        tmux,
        "capture_pane",
        lambda session, lines=20: "❯ [Pasted text #1 +5 lines]",
    )
    monkeypatch.setattr(
        tmux,
        "send_text",
        lambda *args, **kwargs: pytest.fail("must not append to existing composer"),
    )
    monkeypatch.setenv("HC_DELIVERY_LOCK_HOME", str(tmp_path / "locks"))

    result = tmux.deliver_text(session, "second instruction")

    assert result.sent is False
    assert result.submitted_to_tui is False
    assert result.submission_status == "blocked_existing_composer"


def test_empty_delivery_releases_an_existing_paste(monkeypatch, tmp_path: Path) -> None:
    session = make_session(tmp_path, harness="codex")
    panes = iter(
        [
            "› [Pasted Content 1018 chars]",
            "• Working (1s)\n\n› Implement {feature}",
        ]
    )
    calls = []
    monkeypatch.setattr(tmux, "capture_pane", lambda session, lines=20: next(panes))
    monkeypatch.setattr(
        tmux,
        "submit_prompt",
        lambda session: calls.append(("enter", session.name)),
    )
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("HC_DELIVERY_LOCK_HOME", str(tmp_path / "locks"))

    result = tmux.deliver_text(session, "")

    assert result.submitted_to_tui is True
    assert result.submission_status == "released_existing_composer"
    assert calls == [("enter", "dave")]


def test_empty_delivery_retries_without_injecting_another_block(
    monkeypatch, tmp_path: Path
) -> None:
    session = make_session(tmp_path, harness="codex")
    panes = iter(
        [
            "› [Pasted Content 4400 chars]",
            "› [Pasted Content 4400 chars]",
            "• Working (1s)\n\n› Implement {feature}",
        ]
    )
    calls = []
    monkeypatch.setattr(tmux, "capture_pane", lambda session, lines=20: next(panes))
    monkeypatch.setattr(
        tmux,
        "send_text",
        lambda *args, **kwargs: pytest.fail("empty recovery injected text"),
    )
    monkeypatch.setattr(
        tmux,
        "submit_prompt",
        lambda session: calls.append(("enter", session.name)),
    )
    monkeypatch.setattr(tmux.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("HC_DELIVERY_LOCK_HOME", str(tmp_path / "locks"))

    result = tmux.deliver_text(session, "")

    assert result.submitted_to_tui is True
    assert result.submission_status == "released_existing_composer"
    assert result.retry_sent is True
    assert calls == [("enter", "dave"), ("enter", "dave")]


def test_pending_paste_marker_detects_a_wrapped_composer_widget() -> None:
    pane = (
        "• prior output\n\n"
        "›\n"
        "  [Pasted Content 4400 chars]\n\n"
        "  gpt-5.6-sol xhigh"
    )

    assert tmux._pending_paste_marker(pane) == "[Pasted Content 4400 chars]"


def test_send_text_to_pi_without_enter_only_types_literal_text(
    monkeypatch,
    tmp_path: Path,
) -> None:
    calls = []
    session = make_session(tmp_path, harness="pi")

    def fake_run_tmux(args, check=True):
        calls.append(args)
        return type("Result", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(tmux, "run_tmux", fake_run_tmux)
    monkeypatch.setattr(tmux, "_agent_pane_target", lambda session: "%41")

    tmux.send_text(session, "passive notification", enter=False)

    assert calls == [
        [
            "send-keys",
            "-l",
            "-t",
            "%41",
            "--",
            "passive notification",
        ]
    ]


def test_send_text_to_crush_uses_literal_keys(monkeypatch, tmp_path: Path) -> None:
    calls = []
    monkeypatch.setattr(tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(
        tmux,
        "_send_text_literal",
        lambda session, text, enter: calls.append((text, enter)),
    )

    tmux.send_text(make_session(tmp_path, harness="crush"), "hello", enter=True)

    assert calls == [("hello", True)]


def test_send_text_without_enter_only_pastes(
    monkeypatch,
    tmp_path: Path,
) -> None:
    calls = []

    def fake_run_tmux(args, check=True):
        calls.append(args)
        return type("Result", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(tmux, "run_tmux", fake_run_tmux)
    monkeypatch.setattr(tmux, "_agent_pane_target", lambda session: "%41")

    tmux.send_text(
        make_session(tmp_path, harness="opencode"),
        "passive notification",
        enter=False,
    )

    assert calls == [
        ["send-keys", "-l", "-t", "%41", "--", "passive notification"]
    ]


def test_capture_pane_returns_tail_without_trailing_blanks(
    monkeypatch,
    tmp_path: Path,
) -> None:
    calls = []
    pane = "\n".join([f"line {i}" for i in range(1, 41)]) + "\n\n\n"

    def fake_run_tmux(args, check=True):
        calls.append(args)
        return type("Result", (), {"returncode": 0, "stdout": pane})()

    monkeypatch.setattr(tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(tmux, "run_tmux", fake_run_tmux)
    monkeypatch.setattr(tmux, "_agent_pane_target", lambda session: "%41")

    out = tmux.capture_pane(make_session(tmp_path), lines=5)

    assert calls == [["capture-pane", "-p", "-t", "%41"]]
    assert out == "line 36\nline 37\nline 38\nline 39\nline 40"


def test_capture_pane_can_preserve_styles_for_safety_evidence(
    monkeypatch, tmp_path: Path
) -> None:
    calls = []

    def fake_run_tmux(args, check=True):
        calls.append(args)
        return type("Result", (), {"returncode": 0, "stdout": "\x1b[2mhint\x1b[0m\n"})()

    monkeypatch.setattr(tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(tmux, "run_tmux", fake_run_tmux)
    monkeypatch.setattr(tmux, "_agent_pane_target", lambda session: "%41")

    out = tmux.capture_pane(
        make_session(tmp_path), lines=5, preserve_styles=True
    )

    assert calls == [["capture-pane", "-e", "-p", "-t", "%41"]]
    assert out == "\x1b[2mhint\x1b[0m"


def test_capture_pane_rejects_missing_session_and_bad_lines(
    monkeypatch,
    tmp_path: Path,
) -> None:
    import pytest

    monkeypatch.setattr(tmux, "has_session", lambda tmux_session: False)
    with pytest.raises(tmux.TmuxError, match="not running"):
        tmux.capture_pane(make_session(tmp_path))

    monkeypatch.setattr(tmux, "has_session", lambda tmux_session: True)
    with pytest.raises(tmux.TmuxError, match="lines must be >= 1"):
        tmux.capture_pane(make_session(tmp_path), lines=0)


# --- Phase 5: prime_agent delivery validation ---


def test_prime_agent_rejects_newline(tmp_path: Path) -> None:
    session = make_session(tmp_path, harness="prime_agent")
    with pytest.raises(tmux.TmuxError, match="newline"):
        tmux.validate_delivery_text(session, "line one\nline two")


def test_prime_agent_rejects_over_1000_chars(tmp_path: Path) -> None:
    session = make_session(tmp_path, harness="prime_agent")
    with pytest.raises(tmux.TmuxError, match="1000"):
        tmux.validate_delivery_text(session, "x" * 1001)
    tmux.validate_delivery_text(session, "x" * 1000)  # boundary is allowed


def test_prime_agent_accepts_short_single_line(tmp_path: Path) -> None:
    session = make_session(tmp_path, harness="prime_agent")
    tmux.validate_delivery_text(session, "verified artifact at docs/report.md")


def test_prime_agent_uses_literal_send(tmp_path: Path, monkeypatch) -> None:
    session = make_session(tmp_path, harness="prime_agent")
    called = {}
    monkeypatch.setattr(tmux, "has_session", lambda s: True)
    monkeypatch.setattr(tmux, "_send_text_literal", lambda s, t, enter: called.update(literal=True))
    tmux.send_text(session, "hello", enter=True)
    assert called.get("literal") is True
