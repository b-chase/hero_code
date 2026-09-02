"""End-to-end tests for the shared hc-mcp streamable-HTTP transport.

The property under test is the one the whole shared-listener design rests on:
**two agents talking to one process must not be able to see each other's
identity.** Under stdio that was free — a private process per agent — and
these tests exist because moving to one listener spends that guarantee and
buys it back in code.

Run against a real uvicorn server over a real socket with the real MCP client,
not a stubbed app. The failure mode being guarded (identity resolved from
process-wide state instead of per-request state) is invisible to anything that
exercises one caller at a time, and would pass every unit-level test.

`anyio.run` rather than pytest-asyncio: `anyio` is already an mcp dependency,
and this does not warrant a new test dependency.
"""

from __future__ import annotations

import os
import socket
import threading
import time

import anyio
import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from hero_code import caller as caller_mod
from hero_code import mcp_http, mcp_token
from hero_code.state import StateStore


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# Module-scoped, because `build_app` is single-use per process: FastMCP caches
# one StreamableHTTPSessionManager and its run() refuses a second entry. One
# server serving every test here is also closer to the thing being tested.
@pytest.fixture(scope="module")
def _server(tmp_path_factory):
    root = tmp_path_factory.mktemp("mcp-http")
    state_home = root / "state"
    os.environ["HC_STATE_HOME"] = str(state_home)
    try:
        store = StateStore()
        tokens = {}
        for name in ("alpha", "beta", "doomed"):
            directory = root / name
            directory.mkdir()
            session = store.create(name, "codex", directory)
            tokens[name] = mcp_token.issue(session, spawned_by="operator")

        port = _free_port()
        config = uvicorn.Config(
            mcp_http.build_app("127.0.0.1", port),
            host="127.0.0.1",
            port=port,
            log_level="warning",
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        else:  # pragma: no cover - only on a genuinely broken environment
            pytest.fail("hc-mcp http server did not start")

        try:
            yield f"http://127.0.0.1:{port}/mcp", tokens, str(state_home)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
    finally:
        os.environ.pop("HC_STATE_HOME", None)
        # build_app leaves the shared FastMCP instance configured for HTTP.
        caller_mod.set_caller(caller_mod._EnvCaller())


@pytest.fixture()
def live_server(monkeypatch, _server):
    """Re-assert HC_STATE_HOME after conftest's autouse HC_* scrubber.

    The scrubber is function-scoped and strips every HC_* var before each
    test, including the one the module-scoped server resolves its registry
    through on every request.
    """
    url, tokens, state_home = _server
    monkeypatch.setenv("HC_STATE_HOME", state_home)
    return url, tokens


def _whoami(url: str, token: str) -> dict:
    """Call `whoami` over a real MCP client session carrying `token`."""

    async def run() -> dict:
        # The current client takes a preconfigured httpx client rather than a
        # `headers=` kwarg; the bearer rides on that client.
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"}
        ) as http_client:
            async with streamable_http_client(url, http_client=http_client) as (
                read,
                write,
                _,
            ):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool("whoami", {})
                    return result.structuredContent or {}

    return anyio.run(run)


def test_two_tokens_on_one_server_get_their_own_identities(live_server) -> None:
    """The guarantee stdio gave for free and a shared listener has to earn."""
    url, tokens = live_server

    alpha = _whoami(url, tokens["alpha"])
    beta = _whoami(url, tokens["beta"])

    assert alpha["name"] == "alpha"
    assert beta["name"] == "beta"
    assert alpha["directory"] != beta["directory"]


def test_interleaved_callers_do_not_bleed(live_server) -> None:
    """Sequential calls are not enough: a cached resolver passes those."""
    url, tokens = live_server

    names = [
        _whoami(url, tokens["alpha"])["name"],
        _whoami(url, tokens["beta"])["name"],
        _whoami(url, tokens["alpha"])["name"],
    ]

    assert names == ["alpha", "beta", "alpha"]


def test_identity_comes_from_state_not_from_the_caller(live_server) -> None:
    """A caller can present a token; it cannot assert what that token means."""
    url, tokens = live_server

    payload = _whoami(url, tokens["alpha"])

    # spawned_by was recorded server-side at issuance and was never sent by
    # the client on this request.
    assert payload["spawned_by"] == "operator"
    assert payload["harness"] == "codex"


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="absent"),
        pytest.param({"Authorization": "Bearer not-a-token"}, id="unknown"),
        pytest.param({"Authorization": "Basic abc"}, id="wrong-scheme"),
        pytest.param({"Authorization": "Bearer"}, id="malformed"),
    ],
)
def test_requests_without_a_live_token_are_rejected(live_server, headers) -> None:
    url, _ = live_server
    response = httpx.post(
        url,
        headers={"Accept": "application/json, text/event-stream", **headers},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_revoked_token_stops_working_against_a_running_server(live_server) -> None:
    """Teardown has to take effect without restarting the shared listener.

    Uses its own session: the server is shared across this module, so revoking
    alpha would make later tests depend on ordering.
    """
    url, tokens = live_server
    store = StateStore()
    mcp_token.revoke(store.resolve("doomed").number)

    response = httpx.post(
        url,
        headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {tokens['doomed']}",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )

    assert response.status_code == 401
