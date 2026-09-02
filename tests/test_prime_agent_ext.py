"""Phase 3: the generated Prime Agent extension and the hc-tool bridge."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from hero_code import cmd_prime_tool, harness, prime_agent_ext
from hero_code.state import StateStore


def _session(tmp_path: Path, name: str = "hecate"):
    return StateStore(tmp_path / "state").create(name, "prime_agent", tmp_path)


def _env(name: str = "hecate", number: str = "2") -> dict[str, str]:
    """A minimal valid identity env for write_extension (now required)."""
    return {
        "HC_AGENT_NAME": name,
        "HC_AGENT_NUMBER": number,
        "HC_AGENT_HARNESS": "prime_agent",
        "HC_AGENT_DIRECTORY": "/tmp/ws",
        "HC_TMUX_SESSION": f"hc_{number}_{name}",
    }


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))


def test_extension_file_and_dir_are_locked_down(tmp_path: Path) -> None:
    """D6: the generated file is executable code loaded into the agent."""
    path = prime_agent_ext.write_extension(_session(tmp_path), _env())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_extension_is_regenerated_not_appended(tmp_path: Path) -> None:
    session = _session(tmp_path)
    path = prime_agent_ext.write_extension(session, _env())
    path.write_text(path.read_text() + "\n// attacker addition\n")
    rewritten = prime_agent_ext.write_extension(session, _env())
    assert "attacker addition" not in rewritten.read_text()


def test_extension_bakes_in_identity_and_disowns_the_environment(tmp_path: Path) -> None:
    session = _session(tmp_path)
    body = prime_agent_ext.write_extension(session, _env()).read_text()
    assert session.name in body
    assert str(session.number) in body
    assert session.tmux_session in body
    # Identity must never be read from the ambient environment inside a worker.
    assert "process.env" not in body
    assert "unreliable" in body


def test_extension_interpolation_cannot_break_out_of_its_literal(tmp_path: Path) -> None:
    """A hostile workspace path must stay inside its JSON string literal."""
    hostile = tmp_path / 'ws"; evil()//'
    hostile.mkdir()
    session = StateStore(tmp_path / "state").create("dave", "prime_agent", hostile)
    body = prime_agent_ext.write_extension(session, _env()).read_text()
    assert "evil()//" not in body.replace(json.dumps(str(hostile)), "")


def test_registered_tools_are_namespaced_and_limited(tmp_path: Path) -> None:
    """D3 namespacing and D10's nine-tool budget."""
    specs = prime_agent_ext.REGISTERED_TOOLS
    assert len(specs) == 9
    assert all(spec.tool_name.startswith("hc_") for spec in specs)
    # D10: superseded by prime-agent's native sub-agents.
    assert all(spec.hc_name != "start_local_helper_agent" for spec in specs)


def test_extension_uses_the_verified_exec_result_field(tmp_path: Path) -> None:
    """ExecResult exposes `code`, not `exitCode`; the wrong name fails silently."""
    body = prime_agent_ext.write_extension(_session(tmp_path), _env()).read_text()
    assert "result.code" in body
    assert "exitCode" not in body


def test_extension_reinjects_context_at_start_and_after_compaction(tmp_path: Path) -> None:
    body = prime_agent_ext.write_extension(_session(tmp_path), _env()).read_text()
    assert '"session_start"' in body
    assert '"session_compact"' in body


def test_team_credential_path_travels_but_never_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The credential path must exist on disk — identity_payload validates this.
    cred = tmp_path / "team.cred"
    cred.write_text("{}")
    env = {
        "HC_AGENT_NAME": "hecate",
        "HC_TEAM_CREDENTIAL_FILE": str(cred),
    }
    payload = prime_agent_ext.identity_payload(_session(tmp_path), env)
    assert payload["HC_TEAM_CREDENTIAL_FILE"] == str(cred)
    assert not any("token" in key for key in payload)


@pytest.mark.parametrize(
    "key",
    [
        "HC_TEAM_CREDENTIAL_TOKEN",  # the old name-based guard caught this one
        "HC_TEAM_SECRET",            # ...and sailed straight past this one
        "HC_AGENT_API_KEY",
    ],
)
def test_identity_payload_rejects_keys_outside_the_allowlist(
    tmp_path: Path, key: str
) -> None:
    """Secret material must be refused by allowlist, not by name-sniffing.

    The guard this replaced was ``if "token" in key.lower()``, so a credential
    parked under any other name was embedded verbatim into a file the agent
    loads as code. Naming must not be the control.
    """
    env = {"HC_AGENT_NAME": "hecate", key: "eyJhbGciOiJIUzI1NiJ9.secret"}
    with pytest.raises(ValueError, match="not permitted"):
        prime_agent_ext.identity_payload(_session(tmp_path), env)


def test_allowlist_covers_every_key_the_launcher_actually_emits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cross-module contract: harness.hc_agent_env must not outgrow the allowlist.

    These live in different modules, so adding a variable to ``hc_agent_env``
    would otherwise break prime_agent launches at runtime with no local signal.
    Failing here forces the question "may this be baked into agent-loaded
    code?" to be answered at the point the variable is added.
    """
    monkeypatch.setenv("HC_AGENT_NAME", "spawner")  # elicits HC_SPAWNER_NAME
    session = _session(tmp_path)
    emitted = set(harness.hc_agent_env(session))
    assert "HC_SPAWNER_NAME" in emitted, "fixture failed to elicit the spawner key"
    unlisted = emitted - prime_agent_ext._ALLOWED_IDENTITY_KEYS
    assert not unlisted, (
        f"hc_agent_env emits {sorted(unlisted)}, absent from "
        "_ALLOWED_IDENTITY_KEYS; decide whether each may travel in a payload "
        "baked into agent-loaded code, then add it deliberately"
    )


def test_bridge_exposes_registered_and_skill_tools_but_not_the_dropped_one() -> None:
    # No count assertion: a hardcoded length against a hardcoded tuple restates
    # the source, fails on every legitimate addition, and catches nothing. What
    # matters is that every registered tool is dispatchable and that the tool
    # dropped by D10 stays dropped.
    for spec in prime_agent_ext.REGISTERED_TOOLS:
        assert spec.hc_name in cmd_prime_tool.CALLABLE_TOOLS
    assert "team_inbox" in cmd_prime_tool.CALLABLE_TOOLS
    assert "start_local_helper_agent" not in cmd_prime_tool.CALLABLE_TOOLS


def test_bridge_applies_identity_to_the_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, tmp_path: Path
) -> None:
    monkeypatch.delenv("HC_AGENT_NAME", raising=False)
    session = _session(tmp_path)
    identity = json.dumps({
        "HC_AGENT_NAME": "hecate",
        "HC_AGENT_NUMBER": str(session.number),
        "HC_AGENT_HARNESS": "prime_agent",
        "HC_TMUX_SESSION": session.tmux_session,
    })
    assert cmd_prime_tool.main(["whoami", "--identity", identity]) == 0
    assert os.environ["HC_AGENT_NAME"] == "hecate"
    assert json.loads(capsys.readouterr().out)["name"] == "hecate"


def test_bridge_rejects_malformed_payloads() -> None:
    with pytest.raises(SystemExit):
        cmd_prime_tool.main(["whoami", "--identity", "not-json"])
    with pytest.raises(SystemExit):
        cmd_prime_tool.main(["whoami", "--args", "[1,2]"])


def test_bridge_reports_bad_arguments_as_a_tool_error(
    capsys: pytest.CaptureFixture,
) -> None:
    code = cmd_prime_tool.main(["whoami", "--args", json.dumps({"nope": 1})])
    assert code == 1
    assert "invalid arguments" in json.loads(capsys.readouterr().out)["error"]


def test_bridge_scrubs_ambient_identity_before_applying_payload(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    tmp_path: Path,
) -> None:
    """Ambient HC_* from the daemon must not leak into whoami.

    Reproduces the brief's repro: a victim-spawner identity set in the env
    must be invisible when the payload omits those keys.
    """
    monkeypatch.setenv("HC_AGENT_NAME", "prime-bob")
    monkeypatch.setenv("HC_AGENT_NUMBER", "7")
    monkeypatch.setenv("HC_SPAWNER_NAME", "victim-spawner")
    monkeypatch.setenv("HC_AGENT_FAMILY_ID", "fam-of-victim")
    monkeypatch.setenv("HC_AGENT_PARENT_SESSION", "someoneelse")
    monkeypatch.setenv("HC_AGENT_EPHEMERAL", "1")
    monkeypatch.setenv("HC_TEAM_CREDENTIAL_FILE", "/victim/cred.json")
    session = _session(tmp_path, "prime-bob")
    identity = json.dumps({
        "HC_AGENT_NAME": "prime-bob",
        "HC_AGENT_NUMBER": str(session.number),
        "HC_AGENT_HARNESS": "prime_agent",
        "HC_AGENT_DIRECTORY": "/tmp",
        "HC_TMUX_SESSION": session.tmux_session,
    })
    assert cmd_prime_tool.main(["whoami", "--identity", identity]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["spawned_by"] == ""
    assert result["family_id"] == ""
    assert result["parent_session"] == ""
    assert result["ephemeral"] is False


def test_bridge_rejects_non_string_identity_values() -> None:
    """Non-string payload values must fail loudly, not be coerced."""
    with pytest.raises(SystemExit, match="must be a string"):
        cmd_prime_tool.main(
            ["whoami", "--identity", json.dumps({"HC_AGENT_NUMBER": 7})],
        )


def test_bridge_rejects_non_HC_identity_keys() -> None:
    """Non-HC_* keys must not leak into the process environment."""
    with pytest.raises(SystemExit, match="not a valid HC_"):
        cmd_prime_tool.main(
            ["whoami", "--identity", json.dumps({"HC_AGENT_NAME": "x", "PATH": "/tmp/hijack"})],
        )


def test_identity_payload_rejects_nonexistent_credential_path(tmp_path: Path) -> None:
    """A credential path that does not exist is a provisioning bug, not silent."""
    env = {
        "HC_AGENT_NAME": "hecate",
        "HC_TEAM_CREDENTIAL_FILE": str(tmp_path / "does-not-exist.json"),
    }
    with pytest.raises(ValueError, match="does not exist"):
        prime_agent_ext.identity_payload(_session(tmp_path), env)


def test_identity_payload_rejects_relative_credential_path(tmp_path: Path) -> None:
    """A relative credential path is not safe to embed in the extension."""
    env = {
        "HC_AGENT_NAME": "hecate",
        "HC_TEAM_CREDENTIAL_FILE": "relative/path/cred.json",
    }
    with pytest.raises(ValueError, match="absolute path"):
        prime_agent_ext.identity_payload(_session(tmp_path), env)


def test_write_extension_repairs_existing_wrong_mode(tmp_path: Path) -> None:
    """An already-present 0644 file must be repaired back to 0600 on rewrite."""
    session = _session(tmp_path)
    path = prime_agent_ext.write_extension(session, _env())
    os.chmod(path, 0o644)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    prime_agent_ext.write_extension(session, _env())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
