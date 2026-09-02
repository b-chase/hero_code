"""Generate the per-session Prime Agent extension that carries HC identity.

prime-agent's daemon spawns session workers with the *daemon's* environment and
forwards only a fixed five-key allowlist, so ``HC_AGENT_*`` never reaches a
worker. Every other HC harness learns its identity from the environment; for
prime_agent the identity is instead baked into a generated TypeScript extension
loaded with ``-e``.

Security note (D6): the generated file is executable code loaded into the agent.
It lives in a mode-0700 directory, is written mode-0600, and is regenerated
(never appended to) on every launch. Every interpolated value is emitted through
``json.dumps`` so a session name or path cannot break out of its literal.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from .config import prime_agent_runtime_dir
from .models import Session


@dataclass(frozen=True)
class ToolSpec:
    """One hc tool exposed to a prime-agent session."""

    hc_name: str          # the function in hero_code.mcp_server
    tool_name: str        # the LLM-visible name (hc_*-namespaced, D3)
    label: str           # the non-optional UI label for prime-agent 0.7.0
    description: str
    parameters: dict[str, str]   # arg name -> TypeBox constructor


# D10: only the hot nine are *registered*. Registered tools cost their full
# schema on every turn (all 22 measured at ~2,068 tokens); the long tail is
# reached through the `hc` skill instead, which costs only its description
# until invoked. `start_local_helper_agent` is dropped entirely: prime-agent
# has native sub-agents.
REGISTERED_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        "whoami",
        "hc_whoami",
        "whoami",
        "Identify yourself: your HC agent name, number, harness, workspace and focus.",
        {},
    ),
    ToolSpec(
        "list_hc_agents",
        "hc_list_agents",
        "list_agents",
        "List every HC agent across all harnesses with focus and tmux state.",
        {"details": "Type.Optional(Type.Boolean())"},
    ),
    ToolSpec(
        "peek_hc_agent",
        "hc_peek_agent",
        "peek_agent",
        "Read the tail of another HC agent's pane without attaching to it.",
        {"identifier": "Type.String()", "lines": "Type.Optional(Type.Number())"},
    ),
    ToolSpec(
        "message_hc_agent",
        "hc_message_agent",
        "message_agent",
        "Send a direct message to another HC agent in any harness.",
        {
            "identifier": "Type.String()",
            "message": "Type.String()",
            "press_enter": "Type.Optional(Type.Boolean())",
        },
    ),
    ToolSpec(
        "update_hc_focus",
        "hc_update_focus",
        "update_focus",
        "Update an HC agent's focus byline (State: work -> next checkpoint/blocker).",
        {"identifier": "Type.String()", "focus": "Type.String()"},
    ),
    ToolSpec(
        "convo_send",
        "hc_convo_send",
        "convo_send",
        "Send a message into a durable async conversation with another agent.",
        {"to": "Type.String()", "body": "Type.String()"},
    ),
    ToolSpec(
        "convo_inbox",
        "hc_convo_inbox",
        "convo_inbox",
        "List conversations with unread inbound messages.",
        {},
    ),
    ToolSpec(
        "convo_read",
        "hc_convo_read",
        "convo_read",
        "Read the oldest bounded page of unread messages from one conversation.",
        {
            "with_agent": "Type.String()",
            "limit": "Type.Optional(Type.Number())",
            "max_chars": "Type.Optional(Type.Number())",
            "include_checkpoint": "Type.Optional(Type.Boolean())",
        },
    ),
    ToolSpec(
        "handoff",
        "hc_handoff",
        "handoff",
        "Hand work to another HC agent: message plus an updated focus byline.",
        {
            "identifier": "Type.String()",
            "message": "Type.String()",
            "focus": "Type.Optional(Type.String())",
        },
    ),
)


# Every key permitted to travel in a prime-agent identity payload.
#
# An allowlist, not a denylist. The previous guard rejected keys whose *name*
# contained "token", which a key like HC_TEAM_SECRET holding a live credential
# walks straight past. Enumerating what may travel is the only version of this
# check that cannot be defeated by choosing a different name.
#
# Sources: harness.hc_agent_env (the identity every harness receives) and
# cmd_team.provision_session (the provisioned team credential env). A test
# asserts this set covers hc_agent_env's full output, so adding a variable
# there without deciding whether it may be baked into an agent-loaded file
# fails loudly here rather than shipping silently.
_ALLOWED_IDENTITY_KEYS = frozenset({
    "HC_AGENT_NAME",
    "HC_AGENT_NUMBER",
    "HC_AGENT_HARNESS",
    "HC_AGENT_DIRECTORY",
    "HC_TMUX_SESSION",
    "HC_AGENT_FAMILY_ID",
    "HC_AGENT_PARENT_SESSION",
    "HC_AGENT_EPHEMERAL",
    "HC_AGENT_RESUME_ID",
    "HC_AGENT_PROVIDER",
    "HC_AGENT_MODEL",
    "HC_SPAWNER_NAME",
    # From cmd_team.provision_session. Only the credential *path* — the token
    # itself lives in that 0600 file and must never appear here.
    "HC_TEAM_PROJECT_ID",
    "HC_TEAM_CONTEXT_LINEAGE_ID",
    "HC_AGENT_CONTEXT_LINEAGE_ID",
    "HC_TEAM_CREDENTIAL_FILE",
})


def identity_payload(session: Session, env: dict[str, str]) -> dict[str, str]:
    """The authoritative identity for a prime-agent session.

    Deliberately *not* sourced from the environment at run time: inside a
    prime-agent worker the environment belongs to whichever session started the
    daemon. The caller (the ``hc`` launcher's prime branch) builds this dict
    via ``harness.hc_agent_env(session)`` plus the provisioned team credential
    env, so it is the same truth every other harness carries.

    Only the credential *path* travels here, never the token itself — the same
    rule the rest of HC follows for credentials. Enforced by allowlist
    (``_ALLOWED_IDENTITY_KEYS``) rather than by inspecting key names for
    secret-sounding words, which any new name defeats. Values are validated
    too: HC_TEAM_CREDENTIAL_FILE must hold an absolute path that exists on
    disk, so a raw token substituted for the path fails here.
    """
    for key, value in env.items():
        if key not in _ALLOWED_IDENTITY_KEYS:
            raise ValueError(
                f"{key!r} is not permitted in a prime-agent identity payload. "
                "The payload is baked into a file loaded as code by the agent, "
                "so a new key must be reviewed for secret material and added to "
                "_ALLOWED_IDENTITY_KEYS deliberately."
            )
        if not isinstance(value, str):
            raise ValueError(
                f"identity payload value for {key!r} must be a string, "
                f"got {type(value).__name__}"
            )
        if key == "HC_TEAM_CREDENTIAL_FILE":
            # The credential path must be absolute and must exist on disk; a
            # raw token or relative path here is a provisioning bug.
            if not os.path.isabs(value):
                raise ValueError(
                    f"HC_TEAM_CREDENTIAL_FILE must be an absolute path: {value!r}"
                )
            if not os.path.exists(value):
                raise ValueError(
                    f"HC_TEAM_CREDENTIAL_FILE does not exist: {value!r}"
                )
    return dict(env)


def extension_path(session: Session) -> Path:
    return prime_agent_runtime_dir() / "extensions" / f"hc-{session.number}-{session.name}.ts"


def _render(session: Session, env: dict[str, str], bridge: str) -> str:
    identity = identity_payload(session, env)
    context_line = (
        f"You are HC agent {session.name} (session #{session.number}, harness "
        f"prime_agent, tmux session {session.tmux_session}, workspace "
        f"{session.directory}). HC_AGENT_* environment variables are unreliable "
        "inside prime-agent: the daemon leaks the environment of whichever "
        "session started it. This message is authoritative."
    )
    lines: list[str] = [
        "// Generated by hero_code. Do not edit: regenerated on every launch.",
        f"// HC agent {session.name} (#{session.number}).",
        'import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";',
        'import { Type } from "typebox";',
        "",
        f"const HC_IDENTITY = {json.dumps(identity, indent=2)} as const;",
        f"const HC_BRIDGE = {json.dumps(bridge)};",
        f"const HC_CONTEXT = {json.dumps(context_line)};",
        "",
        "async function callHc(pi: ExtensionAPI, tool: string, params: unknown) {",
        "  const result = await pi.exec(HC_BRIDGE, [",
        "    tool,",
        '    "--identity", JSON.stringify(HC_IDENTITY),',
        '    "--args", JSON.stringify(params ?? {}),',
        "  ], { timeout: 60000 });",
        "  const text =",
        "    result.code === 0",
        "      ? result.stdout",
        "      : `hc bridge failed (exit ${result.code}): ${result.stderr}`;",
        '  return { content: [{ type: "text", text }], details: {} };',
        "}",
        "",
        "export default function (pi: ExtensionAPI) {",
    ]
    for spec in REGISTERED_TOOLS:
        props = ", ".join(f"{name}: {ctor}" for name, ctor in spec.parameters.items())
        lines += [
            "  pi.registerTool({",
            f"    name: {json.dumps(spec.tool_name)},",
            f"    label: {json.dumps(spec.label)},",
            f"    description: {json.dumps(spec.description)},",
            f"    parameters: Type.Object({{{props}}}),",
            "    async execute(_toolCallId, params) {",
            f"      return callHc(pi, {json.dumps(spec.hc_name)}, params);",
            "    },",
            "  });",
        ]
    lines += [
        "",
        "  // Identity and workspace context are re-injected at session start and",
        "  // after every compaction. Other HC harnesses get this from hooks;",
        "  // prime-agent has no hook surface, so the extension carries it.",
        "  // deliverAs 'nextTurn' never interrupts an in-flight turn.",
        "  const inject = () =>",
        "    pi.sendMessage(",
        '      { customType: "hc-identity", content: HC_CONTEXT, display: false },',
        '      { deliverAs: "nextTurn" },',
        "    );",
        '  pi.on("session_start", inject);',
        '  pi.on("session_compact", inject);',
        "}",
        "",
    ]
    return "\n".join(lines)


def write_extension(
    session: Session, env: dict[str, str], bridge: str = "hc-tool"
) -> Path:
    """Regenerate this session's extension file and return its path.

    The session's identity env (built by ``harness.hc_agent_env`` plus the
    provisioned team credential env) is embedded here so the generated extension
    can forward it to ``hc-tool`` for every call. ``env`` is required — an empty
    identity silently defeats fixes 1+2 and only surfaces later as a confusing
    "HC_AGENT_NAME is not set" at the first tool call.

    Only the credential *path* travels in ``env`` — tokens are rejected upstream
    in ``identity_payload``.
    """
    path = extension_path(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    rendered = _render(session, env, bridge)
    # Write with mode 0600 atomically: a separate write_text+chmod leaves a
    # umask-perms window on a file that is executable code loaded into the
    # agent (D6). os.open with an explicit mode pins the perms on creation, and
    # the os.fchmod repairs an already-existing file that may have been left
    # writable by a prior process (e.g. a tampered 0644) so a stale file can
    # never survive a relaunch.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(rendered)
    return path
