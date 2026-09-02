# Hero Code

Hero Code (`hc`) is a harness for running multiple coding agents
(Claude Code, Codex, Antigravity CLI, OpenCode, Prime Agent) against a shared local llama-server, with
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
uv sync
uv run hc install
hc hooks install --dir "$PWD"
codex mcp add hc -- "$HOME/.local/bin/hc-mcp"
claude mcp add --scope project hc -- "$HOME/.local/bin/hc-mcp"
hc dave --codex --prompt "Inspect this project" -j
hc ls
hc cc
```

New sessions start in the current directory. A bare identifier joins an
existing session, or creates one with the configured default harness.
Codex's MCP registration is user-level; Claude's is project-scoped. HC supplies
each launched Codex or Claude session's identity to that server entry, and
session tools fail closed in clients not launched by HC. Confirm both clients
report `hc` with `codex mcp list` and `claude mcp list`.

For a machine that also carries personal HC sessions, set a distinct
`HC_STATE_HOME` in the work shell before installing and launching HC (for
example, `$HOME/.local/state/hero_code-work`). Every agent connected to one HC
state root is intentionally within the same coordination boundary; use a
separate OS account or machine when process-level isolation is required.

`hc home` ensures the persistent login shell used by `mobile_agent`. It is
always the shell session `hc_1_home`; HC reserves number 1, starts ordinary
agents at number 2, includes home in every snapshot, and protects it from
ordinary cleanup.

`hc history [directory]` shows the agents HC has observed in a workspace,
including currently active sessions, retained restart snapshots, and the local
start/stop ledger. It is read-only; omit the directory to query the current
working directory.

## How `hc --harness` and `--local` resolve a model

OpenCode can run either hosted or local models. A bare explicit OpenCode
launch is hosted and never silently selects the local helper:

```sh
hc kimi --opencode --provider moonshotai --model kimi-k2.5 --yolo
hc deepseek --opencode --model openrouter/deepseek/deepseek-v4-pro
```

HC persists the provider, model, permission mode, and OpenCode `ses_…`
identity. `hc save`/`hc restore` and `hc <name> --opencode --resume` use that
exact session ID; HC never uses OpenCode's workspace-wide `--continue`.
Use `--opencode --local` when local_brain should supply the model instead.

Run `hc hooks install --dir <project>` once to install the HC-managed global
OpenCode plugin. HC injects its MCP entry only into processes launched by
`hc --opencode`; ordinary OpenCode sessions do not receive pane-control tools.
The plugin injects HC identity/wiki
context on every model turn and compaction, and binds OpenCode's server-issued
session ID back to HC state. Existing operator-owned inline or global
`mcp.hc` configuration is left unchanged.

## Prime Agent (`--prime`)

`hc <name> --prime` launches a Prime Agent session. Prime Agent differs from
the other harnesses in one structural way: it runs as a daemon that spawns
session workers with the *daemon's* environment, so `HC_AGENT_*` environment
variables never reach the agent. HC therefore carries identity in a generated
per-session extension file (loaded with `-e`), not the environment — the
extension also registers the `hc_*` agent tools and re-injects identity and
workspace context at session start and after every compaction.

```sh
hc hecate --prime --prompt "Inspect this project" -j
hc gpt --prime --provider anthropic --model claude-opus-5
hc local --prime --local
```

The harness is independent of the model: a prime_agent session can be driven
by any configured provider (anthropic, openrouter, moonshotai, minimax, or the
local llama-server via the `local_brain` provider), and the operator can still
switch models inside the running session. `--prime --local` resolves the model
from local_brain and selects the `local_brain` provider. Resume uses the exact
transcript path HC dictated at launch; `-c/--continue` is never used because
its newest-in-workspace selector is ambiguous between sibling agents.

`--yolo` is rejected: prime-agent has no permission-bypass flag. HC owns a
single prime-agent daemon separate from the operator's personal one, so
`prime-agent update` on theirs does not disrupt HC agents. See
`HC_PRIME_AGENT_INTEGRATION.md` for the full design.

## Crush (`--crush`)

`hc <name> --crush` launches Charmbracelet Crush in the current workspace.
`--harness crush` is equivalent, and `--yolo` maps to Crush's native
`--yolo` flag. An exact Crush session UUID can be resumed with
`--resume --resume-id <UUID>`.

Hosted Crush sessions select providers and models through `crushrc` or its model
picker, not interactive-launch `--provider`/`--model` flags. Its interactive
command also has no initial-prompt flag, so HC rejects `--prompt` for this
harness instead of silently losing it. Start the pane, join it, and submit the
first prompt in Crush. On the first HC Crush launch, HC also adds a
`local_brain` provider to the operator's global `crush.json` if that provider
name is not already present. Crush discovers the one model currently served by
local_brain through `/v1/models`; HC preserves every unrelated config field and
never replaces an operator-owned `local_brain` entry.

`hc <name> --local --harness crush` promotes Crush into the local-compatible
tier alongside Hermes and Pi. HC resolves and starts local_brain normally,
then generates a workspace/model-scoped `crushrc` under its state directory.
That profile registers the native `llamacpp` provider, selects the resolved
model for both Crush model roles with thinking enabled, registers `hc-mcp`,
disables remote provider updates, and sources the operator's existing global
`crushrc` first when one exists. The operator's ordinary Crush configuration is
not modified.

`hc --harness` is the canonical selector for the session harness.
`hc --local` resolves the running model from the local_brain registry and
uses that entry's `harness_runner` unless an explicit local-compatible
`--harness` override is supplied.

The current promoted lane is the custom `local_agent` harness; compatibility
aliases like `hc --opencode --local` still work, but `hc --local --harness
opencode` is the preferred override form.

```
hc <name> --harness hermes
    │
    └─ Launch Hermes with OpenRouter-hosted models

hc <name> --local
    │
    ├─ Verify start_brain is installed
    │       default: ~/.local/bin/start_brain
    │       if {local_base_url}/models is down, launch start_brain
    │
    ├─ GET {local_base_url}/v1/models   ← whatever llama-server is running
    │       returns { data: [ { id: "<server_alias>", ... } ] }
    │
    ├─ Look up <server_alias> in {local_brain_repo}/models.yaml
    │       finds { opencode_model: "...", harness_runner: "...", harness_agent: "..." }
    │
    ├─ Verify the selected local harness is installed/configured
    │
    └─ Launch:  oj_agent --model <opencode_model> --workspace <cwd> --repl
        or:     oj_agent --model <opencode_model> --workspace <cwd> --prompt ...
        or:     opencode <cwd> --model <opencode_model> [--agent <harness_agent>]
```

Promptless local sessions default to the `local_agent` REPL. Passing
`--prompt` runs a single bounded local-agent task in the tmux pane instead.

The default local_brain install symlinks `~/.local/bin/start_brain`,
`~/.local/bin/oj_agent`, compatibility shim `~/.local/bin/local_agent`, and `~/.config/opencode/opencode.json` from
`~/projects/agent_work/local_brain`. `hc --local` refuses to create the
session if the launcher, registry, running server alias, or selected harness
config do not match; it does not fall back to a remote default.

`local_base_url`, `local_brain_repo`, `local_start_brain`, and
`local_opencode_config` are configurable in
`~/.config/hero_code/config.json`. Defaults:

- `local_base_url`: `http://127.0.0.1:8012/v1`
- `local_brain_repo`: `~/projects/agent_work/local_brain`
- `local_start_brain`: `~/.local/bin/start_brain`
- `local_opencode_config`: `~/.config/opencode/opencode.json`

The `local_brain` registry pins which locally-served models are considered
"blessed" for agent work. If you don't use `--local`, you don't need it.

### Cross-harness local model discovery

`local_brain_info --publish` writes the one currently served, registry-matched
model to `~/.local/state/local_brain/runtime.json`. `hc local-sync` consumes
that versioned record and makes the model selectable without changing each
harness's hosted default:

- OpenCode is validated against local_brain's registry-owned `llamacpp` catalog.
- Crush uses live `/v1/models` discovery and switches provider type when the
  runtime is not llama.cpp.
- Prime Agent and Pi receive an atomically updated `local_brain` entry in their
  respective `models.json` files.
- Hermes receives an atomically updated `providers.local_brain` entry while its
  current `model.provider` remains untouched.

The local_brain launcher runs the sync after it publishes a healthy runtime.
Run `hc local-sync --json` manually to repair or inspect all five integrations.
The command fails closed if the runtime record is malformed or OpenCode's
catalog does not contain the exact advertised model.

For Hermes local sessions, Hero Code materializes the selected profile into a
workspace-specific state directory, replaces `terminal.cwd` with the launched
workspace, and deep-merges `<workspace>/.hermes/config.yaml` when present.
Keep shared MCPs in the profile template and project-only MCPs in that overlay.
HC also places a session-scoped `hc-mcp` identity wrapper first on Hermes's
`PATH`, because Hermes intentionally strips ambient variables from stdio MCP
children. This keeps conversation sender identity correct without weakening
Hermes's general MCP environment allowlist.

## Harnesses

| Flag | Tool | Notes |
|---|---|---|
| `--codex` | OpenAI Codex CLI | default if no flag given |
| `--claude` | Anthropic Claude Code | passes `--name <session>` |
| `--antigravity` / `--gemini` | Google Antigravity CLI | `--gemini` is a compatibility alias; resumes only an exact conversation ID |
| `--opencode` | opencode | use `--opencode --local` to force the legacy local lane |
| `--crush` | Charmbracelet Crush | hosted model/provider come from `crushrc`; use `--local --harness crush` for local_brain |
| `--hermes` / `--harness hermes` | Hermes Agent | defaults to OpenRouter; combine either form with `--local` for local_brain |
| `--shell` | login shell | no agent — just a named tmux pane |

HC-launched Claude agents receive the repository-owned `hc-brief` plugin
through Claude's session-scoped `--plugin-dir`. The advisory communication
profile is therefore consistent across HC workspaces without enabling it for
ordinary Claude sessions. It is reapplied on startup, resume, clear, and
compaction.

The reserved `home` session is a neutral operator shell when launching agents:
it is not exported as `spawned_by`, and `--family` agents started there become
family roots rather than children of Bash. Launches from actual HC agents still
carry their spawner and parent lineage normally.

`--yolo` enables each harness's bypass-permissions mode (where supported).
`--resume` continues a prior harness conversation. Codex skips conversations
that belong to already-running Hero Code agents in the same workspace.
Antigravity resumes only the named HC conversation with an exact UUID — it
never invokes its ambiguous workspace "continue" selector. Saved Codex,
Claude, Antigravity, OpenCode, and Pi sessions retain their exact conversation identity, so
`hc restore` resumes their context instead of merely recreating named panes.
Snapshots also retain the session's `--yolo` permission choice.

For an intentional cross-project handoff, use `--resume --resume-id <ID>`
with a known Codex, Claude, Antigravity, OpenCode, or Pi conversation ID
(OpenCode IDs use `ses_…`; the others use UUIDs). HC starts the session in
the current directory while resuming that exact conversation; it does not use
the workspace-scoped automatic selector.

### Agent focus bylines

The focus shown by `hc ls`, `hc cc`, and Mobile Agent is a compact operational
byline, not a handoff transcript. Use `State: concrete work → next checkpoint
or blocker`. HC normalizes it to one line and accepts 24–160 characters; list
surfaces display a 120-character preview. Put detailed handoffs in the project
wiki or the handoff message body instead. New sessions start with a useful
placeholder until their owner reports a real focus.

### Durable project coordination pilot

`hc team` adds a project-scoped, single-writer coordination ledger for a
machine-checkable card → waiting edge → artifact → verification → notification
flow. Notifications are passive by default; active hints require a detached,
stable, provably idle pane and uncertain tmux delivery is never blindly
repeated. See [HC_TEAM_PILOT.md](HC_TEAM_PILOT.md) for the security contract,
CLI workflow, bounded agent tools, and deliberate pilot limits.

## MCP

Hero Code ships its own MCP server (`hc-mcp`) that exposes the running
session list, focus updates, and inter-agent messaging as tools.
Wire it into any MCP-capable harness's config to let one agent coordinate
others.

`hc` normally leaves MCP configuration to each harness. Antigravity launches
are the exception: before every `hc --antigravity` start or restore, HC
idempotently provisions its workspace hook and creates
`.agents/mcp_config.json`'s `mcpServers.hc` only when that alias is absent.
It never overwrites operator-owned MCP or hook entries.

### Trust model

`hc-mcp` is a **same-user trust boundary**. Any process that can connect
to it (typically every coding agent you've configured to use it) can:

- list every tracked session and its working directory,
- read up to 100 lines from any tracked agent pane via `peek_hc_agent`,
- send arbitrary text into any pane — via `message_hc_agent` / `handoff`
  (synchronous, for one-shot interrupts) or via `convo_send` / `convo_start`
  (durable, unlimited back-and-forth),
- update any session's "focus" string,
- compact a conversation checkpoint via `convo_extend` or `convo compact`,
- read and update its own name-keyed continuity memory.

Inventory, pane, conversation, identity, and team tools require a caller that
maps to a tracked HC session. A user-level MCP entry may still appear in an
ordinary Codex client, but its session tools refuse calls without HC launch
identity. Packaged skill text remains readable without session identity.

The `team_*` pilot tools use a narrower boundary than the legacy pane tools:
each HC session receives a rotating project credential and can mutate/read only
its active project lineage. `hcd` validates that credential and serializes
every mutation into the append-only project ledger. This does not make an
untrusted same-user process harmless—it can still call the legacy pane tools
if those are configured—but it prevents a team intent from silently crossing
project or lineage scope.

In practice this means: **if you wire `hc-mcp` into agent A, and agent A
is compromised by prompt injection from a webpage or untrusted file, A
can drive agent B's session** — through any of the four messaging entry
points above. Agent B's blast radius is whatever permissions B was
launched with — and if B was launched with `--yolo`, that's full shell
access without sandbox or approval prompts.

The four entry points paste payloads through a tmux buffer, so strings like
`"C-c"` or `"Enter"` reach the target pane as text rather than named keys.
Raw control bytes (`\x03`, `\n`, etc.) embedded in the payload, however,
still reach the target pane as bytes — "literal" closes the named-key class
of injection, not the byte-level one. Treat any process that can call these
tools as able to send any keystroke to any tracked pane.

The `convo_*` family has **no send budget**: conversations never freeze and do
not require `convo_extend` to continue. `convo_read` still returns only the
oldest page of new inbound messages by default (five messages / 8,000
characters), and advances the cursor only through messages actually returned.
Those are context-page bounds, not conversation limits. A checkpoint is
included only when explicitly requested. Agents can page the immutable older
archive with `convo_history`, which never changes unread state. `hc convo
compact <a> <b> --summary ...` refreshes a semantic checkpoint;
`convo_extend` remains as a compatibility alias that can do the same but is
never required for sending.

All four message surfaces cap stored inline payloads at 8,000 characters
(roughly 2,000 tokens) and recommend a repository artifact above roughly 4,000
characters. Direct messages and handoffs injected into a Codex TUI have a
stricter 1,000-character safety limit: larger Codex paste widgets have proven
impossible to submit reliably through tmux. Longer analysis belongs in
searchable Markdown or YAML; the inline message should carry the outcome, path,
and exact question or requested action. HC rejects oversize content before
touching the target pane rather than truncating it or leaving a hidden composer
block.

The payload cap limits each injection, not the number of messages, and does not
blunt the *first* injection from a compromised peer. Direct pane messages are
intended for operational one-shots; durable coordination belongs in
conversations.

Delivery logs retain routing metadata and message lengths, never message
bodies. HC state also retains session paths, conversation archives, history,
and continuity snapshots under `HC_STATE_HOME`; treat that directory as
private operational data and remove a retired work profile according to your
organization's retention policy.

### Continuity memory and hooks

Each global HC agent name may own two small replace-in-place memory records
under `~/.local/state/hero_code/identities/<name>/`: up to eight durable keyed
profile facts and a curated current-work capsule. The self-only MCP tools are
`identity_context`, `identity_remember`, `identity_forget`, and
`identity_checkpoint`. Their descriptions explicitly discourage routine
progress logging; project documentation and current user instructions remain
authoritative.

Automatic SessionStart injection is a bounded excerpt: role/team facts are
prioritized, the current capsule is capped, and a raw continuity-gap snapshot
is capped at 6,000 characters. Full stored identity remains available through
the explicit `identity_context` tool.

`hc hooks install --dir <project>` installs lifecycle hooks for Claude Code at
project scope, Codex and OpenCode at user scope, and Antigravity CLI at workspace scope.
Antigravity uses a `PreInvocation` hook to inject HC identity at the start of a
run and its own `.agents/` hook/MCP formats; HC also installs those two
Antigravity workspace entries automatically at launch. Claude/Codex `PostCompact` stores the harness-generated
summary as a separate raw snapshot (last ten retained), so it never overwrites
the curated capsule. A raw snapshot is injected only when HC sees a different
session ID plus a continuity gap. Review/trust all hook configuration before
enabling it. Operator inspection and explicit deletion are available through
`hc identity show|history|clear`.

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
  identity.py     # bounded name-keyed continuity memory
  hooks.py        # native, legacy Gemini, and Antigravity lifecycle shims
  tmux.py         # tmux wrapper, session lifecycle
  mcp_server.py   # FastMCP server exposing hc-mcp tools
```

Tests in `tests/` cover the state store, harness argv construction, and
MCP tool surface.
