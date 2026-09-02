"""Caller-identity resolution for hc-mcp.

Chunk 2a of the MCP identity work. This module provides a single seam through
which every identity read in `mcp_server.py` goes, replacing 21 direct
`os.environ.get("HC_*")` calls scattered across the server.

Why this exists (see wiki/mcp-identity-chunks-2026-08-07.md):

- stdio gives each agent a private server process, so `os.environ` is a
  structural fact about who spawned the process — the process boundary IS
  the auth model.
- `prime_agent` already broke that (forgeable `--identity` payload), and
  streamable HTTP (chunk 3) would break it fully: one shared listener for N
  agents means `os.environ` becomes meaningless.

So identity resolution moves from "read the ambient environment" to an
explicit, swappable lookup. `EnvCaller` reproduces today's reads exactly;
future chunks swap in a token-based caller without touching `mcp_server.py`.

NOT in `identity.py`: that module is agent *memory*
(`identity_remember`/`identity_checkpoint`). Conflating the two names costs
hours.

The active resolver is a `contextvars.ContextVar`, not a module global —
a global would race across concurrent HTTP requests.

**`HC_TEAM_ALLOW_FAKE` is deliberately not a `Caller` field.** It is a
server-side debug flag, not caller identity, and it stays an ambient
`os.environ` read at its one use site (`mcp_server._team_client`). Folding it
in here would let an HTTP caller assert its own debug mode and get a
`FakeTeamClient`. This is not an unfinished port; do not "complete" it.
"""

from __future__ import annotations

import os
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Caller:
    """The identity of the agent invoking an hc-mcp tool.

    Frozen so a swapped-in fake cannot be accidentally mutated mid-turn.
    Fields match the set `EnvCaller` reads from the environment today —
    nothing more, nothing less.
    """

    name: str
    number: str
    harness: str
    directory: str
    tmux_session: str
    spawned_by: str
    family_id: str
    parent_session: str
    ephemeral: bool
    resume_id: str
    context_lineage_id: str
    team_project_id: str
    team_credential_file: str


class CallerResolver(Protocol):
    """A callable that produces a Caller for the current context."""

    def resolve(self) -> Caller: ...


class _EnvCaller:
    """Reproduces today's direct os.environ reads in mcp_server.py.

    Returns empty strings for unset vars — the RuntimeError when
    HC_AGENT_NAME is missing now lives in whoami() (mcp_server.py),
    preserving the original error condition at that call site.
    """

    def resolve(self) -> Caller:
        return Caller(
            name=os.environ.get("HC_AGENT_NAME", ""),
            number=os.environ.get("HC_AGENT_NUMBER", ""),
            harness=os.environ.get("HC_AGENT_HARNESS", ""),
            directory=os.environ.get("HC_AGENT_DIRECTORY", ""),
            tmux_session=os.environ.get("HC_TMUX_SESSION", ""),
            spawned_by=os.environ.get("HC_SPAWNER_NAME", ""),
            family_id=os.environ.get("HC_AGENT_FAMILY_ID", ""),
            parent_session=os.environ.get("HC_AGENT_PARENT_SESSION", ""),
            ephemeral=os.environ.get("HC_AGENT_EPHEMERAL", "") == "1",
            resume_id=os.environ.get("HC_AGENT_RESUME_ID", ""),
            context_lineage_id=os.environ.get("HC_AGENT_CONTEXT_LINEAGE_ID", ""),
            team_project_id=os.environ.get("HC_TEAM_PROJECT_ID", ""),
            team_credential_file=os.environ.get("HC_TEAM_CREDENTIAL_FILE", ""),
        )


# The active resolver. Defaults to EnvCaller; chunk 3 swaps in a token-based
# caller per HTTP request. A ContextVar (not a module global) so concurrent
# requests each see their own resolution.
_caller_var: ContextVar[CallerResolver] = ContextVar(
    "hc_caller", default=_EnvCaller()
)


def resolve_caller() -> Caller:
    """Return the Caller for the current context (swappable)."""
    return _caller_var.get().resolve()


def set_caller(resolver: CallerResolver) -> "object":
    """Set the active resolver for the current context. Returns a token."""
    return _caller_var.set(resolver)


def reset_caller(token: object) -> None:
    """Restore the resolver to its prior state (use the token from set_caller)."""
    _caller_var.reset(token)
