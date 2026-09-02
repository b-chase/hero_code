"""The shared hc-mcp streamable-HTTP listener.

One process fronting every agent, instead of one stdio server per agent. The
reasons, in the order they actually matter:

1. **prime_agent cannot use stdio at all** — it drops every non-http MCP entry,
   which is why the forgeable `hc-tool` bridge exists.
2. **Version coherence.** A stdio server pins the hero_code version from the
   moment its session started. Measured 2026-08-07: 9 of 21 running `hc-mcp`
   processes were too old to see a skill that had just shipped. One listener
   means one version, and a restart reaches everyone.
3. **Capability parity** across harnesses.

Not memory. Measured, the duplicate-stdio overhead is 51.9 MB with system
memory pressure at 0.00. Anyone arguing this on memory grounds has not read
the numbers (`wiki/mcp-identity-chunks-2026-08-07.md`).

**The risk this takes on**, stated plainly: it trades process isolation for
code we have to get right. One listener serving 16 agents has a far larger
blast radius than 16 private processes. That is why identity landed first and
why stdio stays the default.

## How a request becomes an identity

Two mechanisms, and both are load-bearing.

**The resolver is installed per request**, by `BearerAuthMiddleware`, inside
the request's own task. Not once at startup: a ContextVar set in the process's
main thread is invisible to an event loop running in a different thread, and
nothing guarantees which thread serves us.

**The resolver reads identity from `request_ctx`, not from what the middleware
captured.** The transport attaches the Starlette `Request` to every JSON-RPC
message as `ServerMessageMetadata.request_context`, and the lowlevel server
publishes it on the `request_ctx` ContextVar for the duration of the handler.
So `HttpCaller` is stateless — it holds no identity of its own and cannot
carry one request's answer into another's.

Both depend on `stateless_http=True`, which `build_app` asserts. Under a
stateful session the MCP `app.run()` task is spawned at *initialize* time and
predates the request, so the middleware's contextvar would never reach the
tool handler and identity would silently fall back to the server's own
environment. Statelessness is safe here because nothing in `mcp_server.py`
uses sampling, progress, or `Context` — and it makes the restarts that buy us
version coherence free.
"""

from __future__ import annotations

import os
import signal
import sys
import time
import traceback

from mcp.server.lowlevel.server import request_ctx
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from . import mcp_token
from .caller import Caller, reset_caller, set_caller
from .config import (
    DEFAULT_MCP_HTTP_HOST,
    DEFAULT_MCP_HTTP_PORT,
    mcp_http_dir,
    mcp_http_logfile,
    mcp_http_pidfile,
)
from .mcp_token import TokenCaller, TokenError


class McpHttpError(RuntimeError):
    pass


# --- identity ---


def bearer_from_header(value: str | None) -> str | None:
    """Extract a bearer token from an Authorization header value."""
    if not value:
        return None
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = token.strip()
    return token or None


class HttpCaller:
    """Resolves the calling agent from the current request's bearer token.

    Holds no state. Every answer is derived from `request_ctx` at the moment
    a tool asks, so one instance shared across concurrent requests still gives
    each of them their own identity. See the module docstring.
    """

    def resolve(self) -> Caller:
        try:
            context = request_ctx.get()
        except LookupError as exc:
            # Reached only if a tool is invoked outside a request — a bug, not
            # a caller error. Refuse rather than fall back to ambient env,
            # which under a shared server is the *server's* identity.
            raise TokenError(
                "no active MCP request; hc-mcp identity cannot be resolved "
                "outside a request under the HTTP transport"
            ) from exc
        request = getattr(context, "request", None)
        if request is None:
            raise TokenError("active MCP request carries no HTTP request context")
        token = bearer_from_header(request.headers.get("authorization"))
        if token is None:
            raise TokenError("request has no bearer token")
        return TokenCaller(token).resolve()


# --- transport ---


class BearerAuthMiddleware:
    """Reject every request that does not carry a live session's token.

    Raw ASGI rather than `BaseHTTPMiddleware`, which buffers and breaks the
    streaming responses this transport depends on.

    This is the gate; `HttpCaller` is the lookup. Both consult the registry,
    which is a cheap read and keeps the gate independent of whether any
    particular tool bothers to resolve its caller.

    There is no anonymous mode, not on loopback and not for health checks. A
    local listener with an open endpoint is exactly the trust boundary this
    work exists to close.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        token = bearer_from_header(Headers(scope=scope).get("authorization"))
        if token is None or mcp_token.lookup(token) is None:
            response = JSONResponse(
                {"error": "invalid_token", "detail": "a live hc session bearer token is required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        # Install the resolver here rather than once at startup. A ContextVar
        # set in the process's main thread is not visible to a loop running in
        # another thread, and nothing guarantees which thread serves us.
        # Setting it inside the request's own task sidesteps that entirely.
        #
        # This is safe *because the server is stateless*: the per-request task
        # spawns the MCP session task, which copies this context. Under
        # stateful mode the session task predates the request and would not
        # see it — hence the assertion in `build_app`.
        reset = set_caller(HttpCaller())
        try:
            await self.app(scope, receive, send)
        finally:
            reset_caller(reset)


def build_app(host: str = DEFAULT_MCP_HTTP_HOST, port: int = DEFAULT_MCP_HTTP_PORT):
    """Build the authenticated ASGI app for the shared hc-mcp server.

    **Single use per process.** FastMCP caches one `StreamableHTTPSessionManager`
    on the module-level server, and that manager's `run()` raises if entered
    twice. Fine for the real server, which builds one app and serves it;
    anything calling this twice (a test, a reload loop) must run in a fresh
    process.
    """
    # Imported here, not at module scope: importing `mcp_server` builds the
    # whole tool surface, and `cli` imports this module for the lifecycle
    # commands alone.
    from . import mcp_server

    mcp = mcp_server.mcp
    mcp.settings.host = host
    mcp.settings.port = port
    mcp.settings.stateless_http = True
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{host}:{port}", host, "localhost", f"localhost:{port}"],
        allowed_origins=[f"http://{host}:{port}", f"http://localhost:{port}"],
    )
    # Not a preference. `BearerAuthMiddleware` installs the caller resolver in
    # the request's own task, and that only reaches the tool handler because
    # the stateless path spawns the MCP session task from inside that request.
    # If this ever flips to stateful, identity resolution silently falls back
    # to the server's own environment — fail here instead.
    if not mcp.settings.stateless_http:
        raise McpHttpError(
            "hc-mcp http requires stateless_http; per-request identity does "
            "not reach tool handlers under a stateful session"
        )
    return BearerAuthMiddleware(mcp.streamable_http_app())


def serve(host: str = DEFAULT_MCP_HTTP_HOST, port: int = DEFAULT_MCP_HTTP_PORT) -> None:
    """Run the listener in the foreground."""
    import uvicorn

    uvicorn.run(build_app(host, port), host=host, port=port, log_level="info")


# --- lifecycle ---
#
# Mirrors `daemon.py`'s pidfile + double-fork pattern. Mirrored rather than
# imported: `daemon.py` is off-limits, and hcd's loop and this listener have
# nothing else in common. If one gains a fix the other likely needs it too.


def is_running() -> int | None:
    """Return the PID of a live listener, else None (clearing a stale pidfile)."""
    pidfile = mcp_http_pidfile()
    if not pidfile.exists():
        return None
    try:
        pid = int(pidfile.read_text().strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        pidfile.unlink(missing_ok=True)
        return None
    except PermissionError:
        return pid
    return pid


def start(host: str = DEFAULT_MCP_HTTP_HOST, port: int = DEFAULT_MCP_HTTP_PORT) -> int:
    if (pid := is_running()) is not None:
        raise McpHttpError(f"hc-mcp http server already running (pid {pid})")
    mcp_http_dir().mkdir(parents=True, exist_ok=True)
    os.chmod(mcp_http_dir(), 0o700)
    sys.stdout.flush()
    sys.stderr.flush()
    pid = os.fork()
    if pid > 0:
        for _ in range(40):
            time.sleep(0.05)
            if mcp_http_pidfile().exists():
                return int(mcp_http_pidfile().read_text().strip())
        raise McpHttpError("hc-mcp http child did not write pidfile in time")
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    _redirect_stdio_to_logfile()
    mcp_http_pidfile().write_text(f"{os.getpid()}\n")
    exit_code = 0
    try:
        serve(host, port)
    except BaseException:
        traceback.print_exc()
        exit_code = 1
    finally:
        mcp_http_pidfile().unlink(missing_ok=True)
        os._exit(exit_code)


def stop() -> bool:
    pid = is_running()
    if pid is None:
        return False
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except ProcessLookupError:
        mcp_http_pidfile().unlink(missing_ok=True)
        return False
    for _ in range(40):
        time.sleep(0.05)
        if is_running() is None:
            return True
    return True


def _redirect_stdio_to_logfile() -> None:
    mcp_http_dir().mkdir(parents=True, exist_ok=True)
    os.chmod(mcp_http_dir(), 0o700)
    log = open(mcp_http_logfile(), "a", buffering=1)
    os.dup2(log.fileno(), sys.stdout.fileno())
    os.dup2(log.fileno(), sys.stderr.fileno())
    devnull = open(os.devnull, "r")
    os.dup2(devnull.fileno(), sys.stdin.fileno())
