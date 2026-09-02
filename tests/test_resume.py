import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from hero_code import resume
from hero_code.resume import bind_resume_ids, select_inactive_resume_id
from hero_code.state import StateStore


def write_rollout(
    codex_home: Path,
    *,
    session_id: str,
    cwd: Path,
    name: str,
    number: int,
    mtime: int,
) -> None:
    path = codex_home / "sessions" / f"rollout-{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "type": "session_meta",
        "payload": {"session_id": session_id, "cwd": str(cwd)},
    }
    marker = {
        "type": "response_item",
        "payload": {
            "text": f"You are hc agent **{name}** (session #{number}, harness `codex`)."
        },
    }
    path.write_text(json.dumps(meta) + "\n" + json.dumps(marker) + "\n")
    os.utime(path, (mtime, mtime))


def test_bind_resume_ids_matches_hc_identity(
    monkeypatch, tmp_path: Path
) -> None:
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    store = StateStore(tmp_path / "state")
    dave = store.create("dave", "codex", tmp_path)
    write_rollout(
        codex_home,
        session_id="dave-thread",
        cwd=tmp_path,
        name="dave",
        # HC numbers can be recycled between the original launch and restore.
        number=dave.number + 10,
        mtime=10,
    )

    [bound] = bind_resume_ids([dave])

    assert bound.resume_id == "dave-thread"


def write_claude_conversation(
    claude_home: Path,
    *,
    session_id: str,
    cwd: Path,
    name: str,
    mtime: int,
) -> None:
    path = claude_home / "projects" / "workspace" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {"type": "custom-title", "customTitle": name, "sessionId": session_id},
        {"type": "user", "sessionId": session_id, "cwd": str(cwd)},
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    os.utime(path, (mtime, mtime))


def test_bind_resume_ids_discovers_newest_legacy_claude_conversation(
    monkeypatch, tmp_path: Path
) -> None:
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    store = StateStore(tmp_path / "state")
    clive = replace(store.create("clive", "claude", tmp_path), resume_id="")
    write_claude_conversation(
        claude_home,
        session_id="11111111-1111-4111-8111-111111111111",
        cwd=tmp_path,
        name="clive",
        mtime=10,
    )
    write_claude_conversation(
        claude_home,
        session_id="22222222-2222-4222-8222-222222222222",
        cwd=tmp_path,
        name="clive",
        mtime=20,
    )

    [bound] = bind_resume_ids([clive])

    assert bound.resume_id == "22222222-2222-4222-8222-222222222222"


def test_select_resume_excludes_conversation_owned_by_active_agent(
    monkeypatch, tmp_path: Path
) -> None:
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    store = StateStore(tmp_path / "state")
    active = store.create("active", "codex", tmp_path)
    requested = store.create("replacement", "codex", tmp_path)
    write_rollout(
        codex_home,
        session_id="inactive-thread",
        cwd=tmp_path,
        name="old",
        number=99,
        mtime=10,
    )
    write_rollout(
        codex_home,
        session_id="active-thread",
        cwd=tmp_path,
        name=active.name,
        number=active.number,
        mtime=20,
    )

    selected = select_inactive_resume_id(requested, [active, requested])

    assert selected == "inactive-thread"


def test_bound_resume_id_survives_legacy_state_round_trip(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state")
    session = store.create("dave", "codex", tmp_path)
    session_id = "019f586d-3b5d-7c50-b969-a5fe768105dc"
    store.upsert(replace(session, resume_id=session_id))

    assert StateStore(tmp_path / "state").resolve("dave").resume_id == session_id


def write_gemini_conversation(
    gemini_cli_home: Path,
    *,
    session_id: str,
    cwd: Path,
    name: str,
    mtime: int,
) -> None:
    project = gemini_cli_home / "tmp" / "project"
    chats = project / "chats"
    chats.mkdir(parents=True, exist_ok=True)
    (project / ".project_root").write_text(str(cwd))
    path = chats / f"session-test-{session_id[:8]}.jsonl"
    records = [
        {"sessionId": session_id, "kind": "main"},
        {
            "type": "user",
            "content": [
                {
                    "text": f"You are hc agent **{name}** (session #2, harness `gemini`)."
                }
            ],
        },
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    os.utime(path, (mtime, mtime))


def test_bind_resume_ids_discovers_gemini_by_project_and_hc_marker(
    monkeypatch, tmp_path: Path
) -> None:
    gemini_home = tmp_path / "gemini-home"
    monkeypatch.setenv("GEMINI_CLI_HOME", str(gemini_home))
    store = StateStore(tmp_path / "state")
    dave = replace(store.create("dave", "gemini", tmp_path), resume_id="")
    session_id = "11111111-1111-4111-8111-111111111111"
    write_gemini_conversation(
        gemini_home, session_id=session_id, cwd=tmp_path, name="dave", mtime=10
    )

    [bound] = bind_resume_ids([dave])

    assert bound.resume_id == session_id


def test_gemini_resume_never_selects_an_active_conversation(
    monkeypatch, tmp_path: Path
) -> None:
    gemini_home = tmp_path / "gemini-home"
    monkeypatch.setenv("GEMINI_CLI_HOME", str(gemini_home))
    store = StateStore(tmp_path / "state")
    active = replace(store.create("dave", "gemini", tmp_path), resume_id="")
    requested = replace(store.create("dave2", "gemini", tmp_path), resume_id="")
    session_id = "22222222-2222-4222-8222-222222222222"
    write_gemini_conversation(
        gemini_home, session_id=session_id, cwd=tmp_path, name="dave2", mtime=10
    )
    active = replace(active, resume_id=session_id)

    assert select_inactive_resume_id(requested, [active, requested]) == ""


def test_opencode_binding_is_validated_and_resumed_exactly(
    monkeypatch, tmp_path: Path
) -> None:
    import sqlite3
    from hero_code import resume

    state = tmp_path / "state"
    data = tmp_path / "opencode-data"
    data.mkdir()
    monkeypatch.setenv("HC_STATE_HOME", str(state))
    monkeypatch.setenv("OPENCODE_DATA_HOME", str(data))
    db = sqlite3.connect(data / "opencode.db")
    db.execute(
        'CREATE TABLE "session" (id TEXT, directory TEXT, time_updated INTEGER, model TEXT)'
    )
    db.execute(
        'INSERT INTO "session" VALUES (?, ?, ?, ?)',
        (
            "ses_clive",
            str(tmp_path.resolve()),
            123000,
            json.dumps({"providerID": "openrouter", "id": "deepseek/v4"}),
        ),
    )
    db.commit()
    db.close()
    resume.bind_opencode_session("ses_clive", "clive", str(tmp_path))
    session = StateStore(state).create("clive", "opencode", tmp_path)

    assert resume.exact_resume_id(session) == "ses_clive"
    assert resume.select_inactive_resume_id(session, [session]) == "ses_clive"


@pytest.mark.parametrize(
    "session_id",
    [
        "ses_../../../../tmp/escaped",   # defeats a bare startswith("ses_")
        "../../tmp/escaped",
        "ses_a/b",
        "ses_",
        "",
    ],
)
def test_opencode_binding_id_cannot_escape_the_binding_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session_id: str
) -> None:
    """The session id becomes a filename, so validation is path containment.

    Asserts the property, not the guard's shape: whatever check is in place
    must leave every written binding inside the binding directory. The
    original ``startswith("ses_")`` passed "ses_../../../../tmp/x" and wrote
    JSON to an arbitrary path.
    """
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    directory = resume.opencode_binding_dir().resolve()

    with pytest.raises(ValueError, match="invalid OpenCode session id"):
        resume.bind_opencode_session(session_id, "clive", str(tmp_path))

    written = [p.resolve() for p in directory.rglob("*.json")] if directory.exists() else []
    assert all(directory in p.parents for p in written), (
        f"binding escaped {directory}: {written}"
    )
