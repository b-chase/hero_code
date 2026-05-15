from pathlib import Path

from hero_code import mcp_server
from hero_code.state import StateStore


def test_session_payload_uses_state(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HC_STATE_HOME", str(tmp_path / "state"))
    store = StateStore(tmp_path / "state")
    store.create("dave", "codex", tmp_path)
    store.update_status("dave", "reviewing")

    monkeypatch.setattr(mcp_server.tmux, "has_session", lambda tmux_session: True)
    monkeypatch.setattr(mcp_server.tmux, "status", lambda session: type("S", (), {"label": "running"})())

    payload = mcp_server.session_payload()

    assert payload[0]["name"] == "dave"
    assert payload[0]["focus"] == "reviewing"
    assert payload[0]["tmux_state"] == "running"
