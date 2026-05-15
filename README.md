# Hero Code

Hero Code (`hc`) is a harness for running multiple coding agents
(Claude Code, Codex, OpenCode) against a shared local llama-server, with
named tmux sessions and an `hc` CLI. It's the connective tissue between
several agent harnesses, a local model serving stack, and a tmux-based
multiplexing UI — so you can fan out work across named agents, switch
between them, and message them programmatically over MCP.

## Status

Personal tool, public for reference and discussion. Vibe-coded with heavy
AI assistance — the architecture and design calls are mine, but a lot of
the typing was done by the agents this repo orchestrates. That's the point.
Expect rough edges and personal-workflow assumptions; PRs and forks welcome
but don't expect long-term API stability.

## Quick Start

```sh
uv run hc install
hc dave --codex --prompt "Inspect this project" -j
hc ls
hc cc
```

New sessions start in the current directory. A bare identifier joins an
existing session, or creates one with the configured default harness.

## How `hc --local` resolves a model

`hc --local` runs the [opencode](https://opencode.ai) harness against a
locally-served model. The resolution chain:

```
hc <name> --local
    │
    ├─ GET {local_base_url}/v1/models   ← whatever llama-server is running
    │       returns { data: [ { id: "<server_alias>", ... } ] }
    │
    ├─ Look up <server_alias> in {local_brain_repo}/models.yaml
    │       finds { opencode_model: "...", harness_agent: "..." }
    │
    └─ Launch:  opencode <cwd> --model <opencode_model> [--agent <harness_agent>]
```

`local_base_url` and `local_brain_repo` are configurable in
`~/.config/hero_code/config.json`. Defaults:

- `local_base_url`: `http://127.0.0.1:8012/v1`
- `local_brain_repo`: `~/projects/local_brain`

The `local_brain` registry is an optional sibling repo that pins which
locally-served models are considered "blessed" for agent work. If you don't
use `--local`, you don't need it.

## Harnesses

| Flag | Tool | Notes |
|---|---|---|
| `--codex` | OpenAI Codex CLI | default if no flag given |
| `--claude` | Anthropic Claude Code | passes `--name <session>` |
| `--opencode` | opencode | use `--local` to route through the registry |
| `--shell` | login shell | no agent — just a named tmux pane |

`--yolo` enables each harness's bypass-permissions mode (where supported).
`--resume` continues the harness's last session.

## MCP

Hero Code ships its own MCP server (`hc-mcp`) that exposes the running
session list, focus updates, and inter-agent message-sending as tools.
Wire it into any MCP-capable harness's config to let one agent coordinate
others.

`hc` does not configure MCP on the agents it spawns — that's each
harness's job, via its own config file. Whatever MCP servers your harness
already has access to come along for free.

### Trust model

`hc-mcp` is a **same-user trust boundary**. Any process that can connect
to it (typically every coding agent you've configured to use it) can:

- list every tracked session and its working directory,
- send arbitrary text into any pane via `message_hc_agent` / `handoff`,
- update any session's "focus" string.

In practice this means: **if you wire `hc-mcp` into agent A, and agent A
is compromised by prompt injection from a webpage or untrusted file, A
can drive agent B's session.** Agent B's blast radius is whatever
permissions B was launched with — and if B was launched with `--yolo`,
that's full shell access without sandbox or approval prompts.

`message_hc_agent` sends payloads to tmux in literal mode (`send-keys -l`)
so strings like `"C-c"` or `"Enter"` reach the target pane as text rather
than named keys. Raw control bytes (`\x03`, `\n`, etc.) embedded in the
payload, however, still reach the target pane as bytes — "literal" closes
the named-key class of injection, not the byte-level one. Treat any
process that can call `message_hc_agent` as able to send any keystroke
to any tracked pane.

Mitigations: only wire `hc-mcp` into agents you trust to coordinate
others, treat `--yolo` as opt-in per agent, and don't run `hc-mcp` on
shared/multi-user hosts.

## Layout

```
src/hero_code/
  cli.py          # argparse + command dispatch
  config.py       # state/config home, defaults
  harness.py      # build per-harness launch argv, resolve --local
  models.py       # Session dataclass, Harness type alias
  state.py        # JSON-backed session store
  tmux.py         # tmux wrapper, session lifecycle
  mcp_server.py   # FastMCP server exposing hc-mcp tools
```

Tests in `tests/` cover the state store, harness argv construction, and
MCP tool surface.
