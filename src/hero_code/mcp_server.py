from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from .state import StateStore
from . import tmux


mcp = FastMCP("hc-mcp")


def session_payload() -> list[dict[str, Any]]:
    store = StateStore()
    store.prune(lambda session: tmux.has_session(session.tmux_session))
    payload = []
    for session in store.all():
        payload.append(
            {
                "number": session.number,
                "name": session.name,
                "harness": session.harness,
                "directory": session.directory,
                "tmux_session": session.tmux_session,
                "tmux_state": tmux.status(session).label,
                "focus": session.status,
                "created_at": session.created_at,
                "updated_at": session.updated_at,
            }
        )
    return payload


@mcp.tool()
def list_hc_agents() -> list[dict[str, Any]]:
    """List tracked Hero Code agent sessions."""
    return session_payload()


@mcp.tool()
def update_hc_focus(identifier: str, focus: str) -> dict[str, Any]:
    """Update an agent's current focus/blurb by name or number."""
    session = StateStore().update_status(identifier, focus)
    return {
        "number": session.number,
        "name": session.name,
        "focus": session.status,
        "updated_at": session.updated_at,
    }


@mcp.tool()
def message_hc_agent(identifier: str, message: str, press_enter: bool = True) -> dict[str, Any]:
    """Send text to an agent's tmux pane by name or number."""
    session = StateStore().resolve(identifier)
    tmux.send_text(session, message, enter=press_enter)
    return {
        "number": session.number,
        "name": session.name,
        "sent": True,
        "press_enter": press_enter,
    }


@mcp.tool()
def handoff(identifier: str, message: str) -> dict[str, Any]:
    """Update focus and send a handoff message to a Hero Code agent."""
    store = StateStore()
    session = store.update_status(identifier, f"Handoff: {message}")
    tmux.send_text(session, message, enter=True)
    return {
        "number": session.number,
        "name": session.name,
        "focus": session.status,
        "sent": True,
    }


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
