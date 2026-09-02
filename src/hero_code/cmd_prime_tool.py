"""`hc-tool`: the bridge a prime-agent extension calls to reach hc tools.

prime-agent cannot run hc-mcp as an MCP server: it drops every non-http MCP
entry, and its Python side has no stdio transport. Registered extension tools
shell out here instead.

Identity arrives as an explicit ``--identity`` payload rather than being read
from the ambient environment, because a prime-agent worker's environment
belongs to whichever session started the daemon. This process sets the
HC_AGENT_* variables that ``hero_code.mcp_server`` already expects, so the tool
implementations are shared with every other harness rather than duplicated.

Trust boundary: like hc-mcp itself, this is a same-user local interface. It
confers no authority a local process does not already have — the environment it
replaces was equally forgeable. Phase 8 replaces the identity payload with a
per-agent bearer token.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any

from . import mcp_server
from .prime_agent_ext import REGISTERED_TOOLS

# The long tail reachable through the `hc` skill, beyond the registered core.
_SKILL_TOOLS = (
    "convo_start",
    "convo_history",
    "convo_list",
    "convo_extend",
    "identity_context",
    "identity_checkpoint",
    "identity_remember",
    "identity_forget",
    "team_inbox",
    "team_snapshot",
    "work_update",
    "team_action",
    # prime-agent has no MCP prompt surface, so packaged skills are reachable
    # here as tools or not at all.
    "skill",
    "list_hc_skills",
)

CALLABLE_TOOLS = tuple(spec.hc_name for spec in REGISTERED_TOOLS) + _SKILL_TOOLS

# Every HC_* name a prime-agent worker could inherit from the daemon's leaked
# ambient environment. Scrubbing these *before* applying the identity payload
# closes the misrouting vector: without it, vars not present in the payload
# (HC_SPAWNER_NAME, HC_AGENT_FAMILY_ID, …) fall through to the daemon's own
# values and `whoami` reports another session's identity.
#
# Covered by prefix: HC_AGENT_*, HC_TEAM_*, HC_TMUX_SESSION. HC_SPAWNER_NAME
# shares no prefix with the others, so it is listed explicitly.
_SCRUBBED_PREFIXES = ("HC_AGENT_", "HC_TEAM_", "HC_TMUX_SESSION")
_SCRUBBED_EXACT = {"HC_SPAWNER_NAME"}

# The identity payload is baked into a 0600 file by hero_code, so it is not
# attacker-controlled today — but phase 8 turns it into a real trust boundary,
# and the scrub above only clears HC_* keys. Reject any payload key that is not
# an HC_* name so stray keys (PATH, EVIL, …) cannot leak into subprocesses.
_IDENTITY_KEY_RE = re.compile(r"^HC_[A-Z0-9_]+$")


def _scrub_ambient_hc_env() -> None:
    for key in list(os.environ):
        if key.startswith(_SCRUBBED_PREFIXES) or key in _SCRUBBED_EXACT:
            del os.environ[key]


def _apply_identity(raw: str) -> None:
    try:
        identity = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"hc-tool: --identity is not valid JSON: {exc}")
    if not isinstance(identity, dict):
        raise SystemExit("hc-tool: --identity must be a JSON object")
    # The daemon leaks its own HC_* into every worker; a partial mapping would
    # let the leftover keys leak through. Scrub everything we own, then apply
    # the payload verbatim — it is the authoritative identity for this session.
    _scrub_ambient_hc_env()
    for key, value in identity.items():
        if not isinstance(key, str) or not _IDENTITY_KEY_RE.match(key):
            raise SystemExit(
                f"hc-tool: --identity key {key!r} is not a valid HC_* env name"
            )
        if not isinstance(value, str):
            raise SystemExit(
                f"hc-tool: --identity {key!r} must be a string, "
                f"got {type(value).__name__}"
            )
        os.environ[key] = value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hc-tool",
        description="Call a Hero Code agent tool and print its JSON result.",
    )
    parser.add_argument("tool", choices=CALLABLE_TOOLS)
    parser.add_argument("--identity", default="{}", help="JSON identity payload")
    parser.add_argument("--args", default="{}", help="JSON arguments for the tool")
    parsed = parser.parse_args(argv)

    _apply_identity(parsed.identity)

    try:
        arguments: Any = json.loads(parsed.args)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"hc-tool: --args is not valid JSON: {exc}")
    if not isinstance(arguments, dict):
        raise SystemExit("hc-tool: --args must be a JSON object")

    func = getattr(mcp_server, parsed.tool, None)
    if func is None or not callable(func):
        raise SystemExit(f"hc-tool: no such tool: {parsed.tool}")

    try:
        result = func(**arguments)
    except TypeError as exc:
        # A bad argument set is the model's mistake, not a crash: report it as
        # a tool error the agent can correct rather than a traceback.
        print(json.dumps({"error": f"invalid arguments for {parsed.tool}: {exc}"}))
        return 1
    except Exception as exc:  # noqa: BLE001 - surface tool errors verbatim
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}))
        return 1

    json.dump(result, sys.stdout, default=str)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
