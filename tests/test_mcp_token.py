"""Tests for the per-session hc-mcp bearer token registry.

Scope note: these cover the security invariants (file modes, refusal to fall
back, revocation) and the cross-component seam between the token registry and
`StateStore`. They deliberately do not restate `issue`/`lookup` round-tripping
beyond the one case that anchors the rest.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from hero_code import mcp_token
from hero_code.state import StateStore


@pytest.fixture()
def store(monkeypatch, tmp_path: Path) -> StateStore:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    return StateStore()


def _session(store: StateStore, name: str, directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    return store.create(name, "codex", directory)


def test_token_resolves_to_the_session_state_store_holds(store, tmp_path) -> None:
    session = _session(store, "alpha", tmp_path / "alpha")
    token = mcp_token.issue(session, spawned_by="helga")

    caller = mcp_token.TokenCaller(token, store=store).resolve()

    assert caller.name == "alpha"
    assert caller.number == str(session.number)
    assert caller.directory == str(tmp_path / "alpha")
    assert caller.spawned_by == "helga"


def test_two_tokens_resolve_to_their_own_sessions(store, tmp_path) -> None:
    """The property the shared HTTP transport depends on entirely."""
    one = _session(store, "one", tmp_path / "one")
    two = _session(store, "two", tmp_path / "two")
    token_one = mcp_token.issue(one)
    token_two = mcp_token.issue(two)

    assert mcp_token.TokenCaller(token_one, store=store).resolve().name == "one"
    assert mcp_token.TokenCaller(token_two, store=store).resolve().name == "two"


@pytest.mark.parametrize("bad", ["", "not-a-real-token", "!!!"])
def test_unknown_token_raises_and_never_falls_back(store, monkeypatch, bad) -> None:
    """A silent downgrade to ambient env is the bug this design removes."""
    monkeypatch.setenv("HC_AGENT_NAME", "some-other-agent")

    with pytest.raises(mcp_token.TokenError):
        mcp_token.TokenCaller(bad, store=store).resolve()


def test_revoked_token_stops_resolving(store, tmp_path) -> None:
    session = _session(store, "gone", tmp_path / "gone")
    token = mcp_token.issue(session)

    assert mcp_token.revoke(session.number) is True

    with pytest.raises(mcp_token.TokenError):
        mcp_token.TokenCaller(token, store=store).resolve()


def test_token_outliving_its_session_raises(store, tmp_path) -> None:
    """Distinct path from revocation: the registry entry survives, the session does not."""
    session = _session(store, "orphan", tmp_path / "orphan")
    token = mcp_token.issue(session)
    store.delete(session.number)

    with pytest.raises(mcp_token.TokenError, match="no longer exists"):
        mcp_token.TokenCaller(token, store=store).resolve()


def test_reissuing_drops_the_previous_token(store, tmp_path) -> None:
    """Otherwise relaunching a session leaves an orphan key revoke never clears."""
    session = _session(store, "again", tmp_path / "again")
    first = mcp_token.issue(session)
    second = mcp_token.issue(session)

    assert mcp_token.lookup(first) is None
    assert mcp_token.lookup(second) == session.number


def test_registry_is_0600_in_a_0700_directory(store, tmp_path) -> None:
    session = _session(store, "modes", tmp_path / "modes")
    mcp_token.issue(session)
    path = mcp_token.registry_path()

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_registry_never_stores_the_token_itself(store, tmp_path) -> None:
    session = _session(store, "hashed", tmp_path / "hashed")
    token = mcp_token.issue(session)

    assert token not in mcp_token.registry_path().read_text()


def test_corrupt_registry_raises_rather_than_resetting(store, tmp_path) -> None:
    session = _session(store, "corrupt", tmp_path / "corrupt")
    mcp_token.issue(session)
    mcp_token.registry_path().write_text("{ this is not json")

    with pytest.raises(mcp_token.TokenError, match="unreadable"):
        mcp_token.lookup("anything")


def test_team_fields_come_from_the_credential_file_not_the_caller(
    store, monkeypatch, tmp_path
) -> None:
    """Cross-component seam: identity must not depend on caller-supplied team env."""
    session = _session(store, "teamed", tmp_path / "teamed")
    token = mcp_token.issue(session)
    credentials = tmp_path / "state" / "team" / "session-credentials"
    credentials.mkdir(parents=True, exist_ok=True)
    path = credentials / f"hc-{session.number}.json"
    path.write_text(json.dumps({"project_id": "proj-real", "context_lineage_id": "lin-real"}))
    monkeypatch.setenv("HC_TEAM_PROJECT_ID", "proj-forged")

    caller = mcp_token.TokenCaller(token, store=store).resolve()

    assert caller.team_project_id == "proj-real"
    assert caller.context_lineage_id == "lin-real"
    assert caller.team_credential_file == str(path)
