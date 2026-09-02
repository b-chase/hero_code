# HC × prime-agent: first-class harness integration design

Status: design proposal. No implementation yet. Derived from read-only investigation of
prime-agent v0.7.0 (`$NVM_DIR/.../lib/node_modules/prime-agent`) and the HC seams in
`src/hero_code/`. Evidence lives in `/tmp/pa_findings/*.md`.

Harness enum value: `prime_agent`. CLI flag: `--prime`. Distinct from the existing `pi`
local_brain runner, which is unrelated.

---

## 0. Executive summary

prime-agent does **not** fit the mold of HC's existing harnesses, and forcing it into that mold
would fail. Three of HC's four integration primitives have no direct equivalent:

| HC primitive | Existing harnesses | prime-agent |
|---|---|---|
| Identity via `HC_AGENT_*` env | codex/claude/opencode | **Impossible** (daemon eats env) |
| hc-mcp as stdio MCP server | codex/claude/opencode | **Impossible** (non-http dropped) |
| Pane text injection for delivery | all | **Possible but inferior** |
| Resume by captured conversation ID | codex/claude/opencode | **Better**: HC dictates the path |

The good news is that each impossibility has a *strictly better* replacement. The integration is
not a port of the OpenCode pattern; it is a smaller, safer design built on three
prime-agent-native mechanisms: a **generated per-session extension**, a **dictated session file
path**, and **out-of-band send/list**.

---

## 1. Architecture decision

**Shared daemon + generated per-session extension.** Rejected alternative: per-agent config root
(`PRIME_AGENT_CODING_AGENT_DIR`) + per-agent `--daemon-socket`.

### Why the per-agent config root was rejected

The earlier hypothesis was that HC could mint `~/.local/state/hc/prime-agent/<n>_<name>/` per
agent, giving each its own `settings.json`, `mcpServers`, skills, and `sessions/`. Testing killed
it. Launching an interactive prime-agent in a tmux pane with `PRIME_AGENT_CODING_AGENT_DIR` set
to an isolated root produced:

- the session file in the **real** `~/.prime/agent/sessions/` (count 3 -> 4),
- only a `.lock` in the isolated root.

The agent dir is resolved by whichever process **owns the session**, and on a shared socket that
is the pre-existing daemon. The override only takes effect if the pane also spawns its own
daemon via `--daemon-socket`, which costs a measured **~160 MB RSS per agent** (113 MB supervisor
+ 47 MB catalog child) — about **2.9 GB for 18 agents** — and fragments `prime-agent list/send`
into per-agent fleets, breaking the global view.

**This is unnecessary.** Everything the config root was wanted for is available per-run:

| Want | Per-run mechanism (forwarded to the session's worker) |
|---|---|
| Distinct toolkit | `-e/--extension`, `--skill` (repeatable) |
| Restricted tools | `-t/--tools` allowlist, `-nbt` |
| Distinct model | `--provider` / `--model` / `--models` / `--thinking` |
| Distinct persona/identity | `--append-system-prompt` (repeatable) |
| Distinct workspace | `--cwd` + project `<cwd>/.prime/agent/` roots |
| Exact session | `--resume <abs path>` |

So per-agent toolkits — the claude/gpt/local split — are achieved with **flags, not filesystem
isolation**, at zero memory cost. The config root remains available as an opt-in escape hatch for
an agent that genuinely needs credential or MCP isolation, accepting the daemon cost.

---

## 2. The three core mechanisms

### 2.1 Identity: a generated per-session extension

`HC_AGENT_*` cannot reach a prime-agent worker. Resident (interactive) workers are spawned with
`{...daemon process.env, ...launchEnv}`, and `launchEnv` is only populated for client-owned
sessions; per-client forwarding is a fixed 5-key `HERDR_*` allowlist. This is not a quirk, it is
the architecture — and it is exactly the bug that made this agent misreport itself as
`hc_19_prime` when it is `hc_4_hecate`.

Therefore **identity must be baked into a file, not passed through the environment.**

At launch HC generates `~/.local/state/hc/prime-agent/<number>_<name>.ts` containing frozen
identity constants and registers the HC tool surface:

```ts
const HC = { name: "hecate", number: 4, harness: "prime_agent",
             directory: "/work/hero_code",
             tmuxSession: "hc_4_hecate",
             teamCredentialFile: "/run/user/1000/hc/team/hc_4_hecate.cred" } as const;
export default function (pi) {
  for (const tool of HC_TOOLS) pi.registerTool(makeBridge(tool, HC));
  pi.on("session_start", ctx => injectIdentityAndWiki(ctx, HC));
  pi.on("session_compact", ctx => injectIdentityAndWiki(ctx, HC));
}
```

launched as `prime-agent -e <that file> --append-system-prompt "<hc identity marker>"`.

This mirrors `opencode_plugin.js` (a shim that shells out to an `hc` binary) but is strictly more
capable: one extension replaces **both** the MCP server and the hook plugin, because
`pi.registerTool()` provides LLM-callable tools and `pi.on()` provides lifecycle hooks.

Note the credential handling: the extension carries the **path** to the team credential file,
never the token — consistent with the HC Team rule that plain tokens never enter command lines,
events, or logs. This matters because `HC_TEAM_CREDENTIAL_FILE` is also destroyed by the daemon
env boundary, so team tools would otherwise silently fail to authenticate.

### 2.2 hc-mcp: replaced by registered tools

prime-agent parses `type: "stdio"` MCP entries in its settings type but the host **silently drops
every non-http entry** ("stdio servers self-manage in Python"); the Python side is HTTP-only. MCP
is also not exposed as tools — it is a Python skill in the kernel. So the codex/claude/opencode
stdio-injection pattern has no equivalent and `_HC_MCP_TOOLS` pre-approval is meaningless here.

The 22 hc tools are instead registered by the extension, each bridging to a small
`hc-tool <name> --json` CLI over the existing `hc` Python implementation. This has a real
security bonus: prime-agent has **no permission prompt** for registered tools, so the pre-approval
dance that claude needs (`--allowed-tools`) disappears — but it also means HC must treat tool
registration itself as the trust boundary and keep the bridge argument-validated.

### 2.3 Resume: dictate, don't discover

`resolveSessionPath()` treats any selector containing `/` or ending `.jsonl` as a path **with no
existence check**, and a missing path starts a fresh session at exactly that path. So:

```
resume_id = ~/.prime/agent/sessions/hc-<number>-<name>-<uuid4>.jsonl
launch    = prime-agent --resume <resume_id> ...
```

One flag, one code path: it creates the session on first launch and resumes it forever after.
**`resume.py` needs no scanning branch for this harness at all** — a genuine simplification
versus codex/claude/antigravity/opencode, all of which need log-scraping discovery.

`-c/--continue` must never be emitted: it resolves to the newest-mtime session whose header `cwd`
matches, which is precisely the ambiguous workspace-global selector HC already forbids for
Antigravity and OpenCode, and sibling agents routinely share a workspace.

---

## 3. Delivery and notification: the biggest win

**HC should not type into prime-agent panes at all.**

`prime-agent send <selector> -- <message>` goes client -> daemon -> worker prompt queue,
bypassing the TUI composer entirely. It auto-queues when the target is busy
(`isStreaming || isCompacting || isRetrying || isBashRunning || unfinishedActionCount > 0`) and
returns a receipt of `delivered` or `queued`.

The consequence for HC Team is significant. The pilot's `active_eligible` wake path requires two
stable observations >=400 ms apart, a detached session, a provably empty composer, and a provably
idle harness — an elaborate protocol that exists because tmux delivery is not exactly-once and a
half-typed human prompt must never be clobbered. **None of that is needed here.** There is no
keystroke, no Enter, no draft to clobber, and the receipt gives HC a definite delivery
classification instead of an inferred one.

Idle detection likewise moves out-of-band: `prime-agent list --json` reports
`activity: idle|working`, `isStreaming`, `isCompacting`, `isBashRunning`,
`unfinishedActionCount`, `attachedClients` — structured signals rather than pane scraping.

This should reduce `ambiguous` outcomes for prime-agent targets close to zero.

---

## 4. Pitfalls and challenges

Ordered by severity.

1. **Unrestricted external send (security).** Family-reach (`assertAgentFamilyReach`) is enforced
   only when `--from` names a sending session. A bare CLI `send` from any local process can
   message **any** agent. HC must always pass `--from`, and should document that prime-agent's
   local trust boundary is the Unix socket, matching hc-mcp's own same-user trust assumption.
2. **The daemon env leak is pre-existing and already wrong today.** Every currently running
   prime-agent session inherits `HC_AGENT_*` from whichever pane started the daemon at 09:18.
   Any HC feature that trusts ambient env inside a prime-agent is already broken. The generated
   extension fixes HC-launched agents; a `hc doctor` check should flag the mismatch.
3. **`RLM_DEPTH` leaks into launched sessions**, so a pane launched from inside an RLM session is
   misclassified as a sub-agent (observed: `rlmDepth: 1` on a root session). HC must unset it.
4. **Composer draft is client-side and not exposed out-of-band.** If HC ever falls back to pane
   injection it *cannot* prove the composer is empty, so the fail-closed rule must hold: unknown
   classification -> passive + backoff, never type.
5. **Resuming a live session throws `SessionAlreadyActiveError`** (leases are a sha256 mutex).
   `hc restore` must check liveness before resuming, not just path existence.
6. **`-e` is documented as "only for quick tests."** It is the only session-scoped path and is a
   forwarded runtime config field, but HC depends on an under-promised surface; pin the
   prime-agent version and add a smoke test.
7. **Pane fallback details, if ever used:** marker is `" >  "` not `›`/`❯`; the empty-composer
   placeholder is truecolor `38;2;113;113;122`, which HC's `_ANSI_DIM` (SGR 2) will not match; a
   paste chip appears at >1000 chars or >10 lines, unmatched by `_PASTE_MARKER_RE`; `Enter`
   submits and newline needs shift+enter (requiring `extended-keys-format csi-u`, while HC panes
   run `xterm`). So: literal-send set, both char limits at 1000, and **forbid newlines**.
8. **Help-text bug:** `--steer`/`--follow-up` are advertised by `prime-agent help send` but
   rejected by `parseSendArgs`. Do not emit them.
9. **`--no-session` agents are invisible** to `list`/`send`. HC must never use it.
10. **Version coupling.** Four behaviors HC would rely on (path-dictation without existence check,
    `-e` forwarding, send auto-queue, `list --json` fields) are internal. Pin and smoke-test.
11. **Orphaned resident workers on `hc cleanup` (lifecycle mismatch).** HC-launched sessions are
    `lifecycle: "resident"`, owned by the daemon, not the pane. Killing the tmux session kills
    only the client; the worker keeps running. Idle eviction defaults to
    `DEFAULT_IDLE_EVICTION_MINUTES = 90`, so an orphan can hold memory for 90 minutes — and
    **never** evicts if the operator set `idleEvictionMinutes: "off"`, or if the session
    registered a heartbeat or cron job (`!hasRegisteredHeartbeat && !hasRegisteredCronJob` are
    preconditions for eviction). `hc cleanup`/`cleanup-all`/`restore` must explicitly
    `prime-agent stop <selector>` in addition to killing the pane, or HC leaks agents. This also
    means a crashed pane can be re-attached rather than restarted — a perk, if HC models it.
12. **Extension load failure — NARROWER THAN FIRST ASSESSED (corrected by test).** The original
    claim was that `loadExtensions()` collects errors and continues, silently yielding a toolless
    agent. Measured behavior for an **explicitly `-e`-passed** extension is the opposite and much
    better: a parse failure is **fatal in both print and interactive mode**, exiting 1.
    Verified: `prime-agent --no-session -e broken.ts -p "..."` -> exit 1; the same launch in a tmux
    pane printed `Error: Failed to load extension ... ParseError` and `PA_EXIT=1`. The
    collect-and-continue path applies to *auto-discovered* extensions (directory scan), which HC
    does not use. So HC gets a loud failure and a dead pane, not a healthy-looking husk.
    **Residual risk remains, so D4 still applies:** the extension can load cleanly while the
    `hc-tool` bridge is missing or broken, which *is* silent — the tools exist but every call
    returns an error string. D4's assertion must therefore probe the bridge end to end, not merely
    confirm the extension parsed.
13. **Tool-name collisions.** prime-agent's builtin tools include `bash`, `edit`, `ipython`,
    `rename`. HC's surface has `rename`-adjacent and `handoff`/`whoami` style names, so every
    registered tool must be namespaced (`hc_*`) to avoid shadowing a builtin — there is no
    `mcp__hc__` prefix here to do it automatically.
14. **The generated extension is executable code injected into the agent.** Unlike an env var or a
    config entry, `-e <file>` is arbitrary TypeScript run in the worker. If any other local
    process can write that file, it is straightforward RCE inside every HC prime-agent session.
    It must live in a mode-`0700` HC-owned state dir with mode-`0600` files, be regenerated (not
    appended to) at each launch, and never interpolate unvalidated agent names or paths — the
    same discipline `state.py` hardening already applies.
15. **Send limits are a real ceiling for HC Team bursts.** 16,384 chars per message, 20 pending,
    3/sec. HC Team fan-out or a large handoff can exceed these; delivery code needs chunking or
    backpressure and must treat a rate-limit rejection as a retryable, not a lost, notification.
16. **`prime-agent update` restarts the daemon.** A restart manifest exists
    (`getDaemonUpdateRestartManifestPath`). An operator running `update` would disrupt every HC
    prime-agent session simultaneously. UNCERTAIN whether sessions are restored transparently;
    worth confirming before relying on long-lived agents.

---

## 5. Unexpected perks

1. **Delivery without a proven-idle boundary** (§3) — removes HC Team's hardest precondition.
2. **Structured idle/activity signals** instead of ANSI scraping — no spinner heuristics.
3. **No resume discovery code at all** — the only harness where `resume.py` stays untouched.
4. **One extension replaces both the MCP server and the hook plugin**, and adds `session_compact`
   context re-injection, which the `shell` harness gets none of today.
5. **No permission prompts** for registered tools — `_HC_MCP_TOOLS` pre-approval becomes moot.
6. **Native sub-agents (RLM).** prime-agent spawns and tracks its own children with
   parent/child/sibling messaging and depth tracking. This is a ready-made substrate for the
   *budgeted leader-to-worker delegation* lane in `IMPROVEMENT_IDEAS_2026-05-03.md` — worker
   profiles, isolated contexts, and structured returns already exist.
7. **`--goal` / `--goal-token-budget`** map directly onto that same budgeted-delegation idea.
8. **`--autonomous` with `--autonomous-gate <command>`** is a mechanically-verifiable completion
   gate — a natural fit for HC Team's deterministic verification (digest/Git-commit compare).
9. **Git provenance is recorded in the session header** (`repoUrl`, `commit`, `branch`), which
   aligns with the pilot's requirement that a changed Git head makes evidence `stale`.
10. **Daemon-owned sessions survive pane death.** The flip side of pitfall 11: an HC agent whose
    tmux pane is killed (or whose terminal crashes) keeps its full context and can be re-attached
    rather than restarted. No other HC harness has crash-survivable agent state.

---

## 6. Seam checklist

| # | Seam | Files | Notes |
|---|---|---|---|
| 1 | Type/validation | `models.py:13`, `config.py:114`, `cli.py:288`, `parse_harness()` | add `prime_agent`, `--prime` |
| 2 | Launch | `harness.py:agent_command()` | `--resume <path>`, `-e`, `--append-system-prompt`, `--provider/--model`, unset `RLM_DEPTH` |
| 3 | Identity | new `prime_agent_extension.ts` generator | replaces `_hc_agent_env` for this harness |
| 4 | Tools | new `hc-tool` bridge CLI | replaces stdio MCP |
| 5 | Resume | `cli.py:500/879`, `state.py:417` | `resume_id` = abs path; **no** `resume.py` branch |
| 6 | Hooks | extension `session_start` / `session_compact` | replaces `hooks.py` dispatch |
| 7 | Delivery/idle | `tmux.py:172`, `team_notify.py:23/71/102/146`, `daemon.py:367` | prefer `send`/`list --json`; pane path fail-closed |
| 8 | Tests | 7 test modules | + version smoke test |
| 9 | Docs | `README.md`, `wiki/README.md` | document file-identity asymmetry |

## 6b. Agreed decisions (operator-confirmed)

| # | Decision |
|---|---|
| D1 | **One HC-owned daemon**, not per-agent and not the operator's personal one: `--daemon-socket /run/user/$UID/hc/prime-agent.sock`. ~160 MB total. Isolates `prime-agent update` blast radius; HC's daemon starts from `hc`'s identity-free env so the leak becomes fail-empty, not fail-wrong. |
| D2 | Reject `--yolo` for `prime_agent` (no `--dangerously-*` equivalent), as `pi`/`local_agent` already do. |
| D3 | Namespace every registered tool `hc_*` (pitfall 13). |
| D4 | Assert the extension actually loaded after launch; mark the session degraded otherwise (pitfall 12). |
| D5 | `hc cleanup`/`cleanup-all` must `prime-agent stop` in addition to killing the pane; add a general orphan check to `hc doctor` for **all** harnesses (pitfall 11). |
| D6 | Generated extension lives in a mode-`0700` HC dir, mode-`0600` files, regenerated per launch (pitfall 14). |
| D7 | Do not emit `--steer`/`--follow-up` (pitfall 8) or `--no-session` (pitfall 9). |
| D8 | Pin the prime-agent version; `hc doctor` smoke-tests the four internal behaviors (pitfall 10). |
| D9 | Global keybinding `{"tui.input.newLine": "ctrl+j"}` in `~/.prime/agent/keybindings.json`. APPLIED. |

### Why the shared HC daemon does NOT break project scoping

CONFIRMED (`core/agent-session-services.js:createAgentSessionServices`): services are built
**per session** from that session's `cwd` —
`SettingsManager.create(cwd, agentDir)`, `new McpManager({getUserServers: () => settingsManager.getMcpServers()})`,
and `DefaultResourceLoader({cwd, agentDir, settingsManager})`.

| Scope | Source | Shared daemon effect |
|---|---|---|
| Project MCP servers | `<cwd>/.prime/agent/settings.json` | **Per session.** Preserved. |
| Project extensions/skills/prompts/themes | `<cwd>/.prime/agent/*` | **Per session.** Preserved. |
| Project `SYSTEM.md`/`APPEND_SYSTEM.md`, `AGENTS.md` | `<cwd>` + ancestors | **Per session.** Preserved. |
| Per-agent toolkit | `-e`, `--skill`, `-t`, `--provider/--model` | **Per session** (forwarded in the `create` command). Preserved. |
| Identity | generated extension + `--append-system-prompt` | **Per session**, file-based, never env. Separated. |
| Global settings / `auth.json` / `models.json` | `agentDir` | Shared — intended (one credential set). |

So project-specific MCPs and plugins keep working and identities stay separate. **One caveat:**
project MCP entries only take effect if they are `type: "http"`; a project-scoped *stdio* MCP is
silently dropped (pitfall/§2.2), and that is true today with or without HC.

## 7. Resolved decisions (were open)

| # | Decision |
|---|---|
| D10 | **Tool surface: 9 registered + 12 via skill.** Registered tools cost their full schema every
turn (measured: all 22 = 8,273 chars ~ 2,068 tok/turn); prime-agent *skills* are progressively
disclosed and cost only a description until invoked. Register the hot 9 — `whoami`,
`list_hc_agents`, `peek_hc_agent`, `message_hc_agent`, `update_hc_focus`, `convo_send`,
`convo_inbox`, `convo_read`, `handoff` (~920 tok/turn). Expose the long tail — all `team_*`, all
`identity_*`, `convo_start/history/list/extend` — through a single `hc` skill documenting the
`hc-tool` CLI. Saves ~1,148 tok/turn. **Drop `start_local_helper_agent` entirely** (superseded by
native RLM subagents). Accepted risk: team tools become less discoverable, and teams already has
weak organic uptake. |
| D11 | **Build the `hc-tool` bridge in phase 3, retire it in phase 8.** Phase order is unchanged;
the throwaway bridge is accepted as the safer path versus reordering to land HTTP transport first. |
| D12 | **`MAX_INLINE_MESSAGE_CHARS` stays 8000.** No change to `convos.py:45`. |
| D13 | **No special prime-agent delivery path.** `hc-convo` is store-based and needs nothing;
`message_hc_agent` injects into the pane. `prime-agent send` only reaches prime-agent agents, so a
dedicated out-of-band path would bifurcate `message_hc_agent` by target harness — exactly the
asymmetry to avoid. Phase 5 keeps only the pane hardening (fail-closed composer detection, 1000-char
limits, newline rejection, literal-send); prime agents use `hc-convo`/`message_hc_agent` like every
other harness. `prime-agent send` remains a possible future optimization for prime-to-prime traffic. |

Rationale for the D10 overlap analysis: prime-agent's native `agent_message`/`agent_observe`/RLM
subagents reach only *prime-agent* agents, whereas HC's tools reach the whole mixed fleet
(codex/claude/opencode/antigravity). The overlap is scope, not function, so the HC surface cannot
simply be dropped as redundant.

## 8. Implementation plan

Phases are ordered so each one is independently landable and testable. Phases 1-2 are
prerequisites; 3-6 are separable.

| Phase | Scope | Seams | Risk | Status |
|---|---|---|---|---|
| 0 | Branch (`prime-agent-harness`); pin prime-agent version | - | none | DONE |
| 1 | Harness registration: enum, config validation, `--prime` flag, `parse_harness` | 1 | low | DONE |
| 2 | Launch + resume: `agent_command` branch, dictated `.jsonl` path, HC daemon socket (D1), unset `RLM_DEPTH`, reject `--yolo` (D2), provider/model + `--local` | 2, 5 | low | DONE |
| 3 | Extension generator + `hc-tool` bridge: identity, `hc_*` tools (D3), `session_start`/`session_compact` injection, 0600 perms (D6) | 3, 4, 6 | **high** | DONE (verified against live prime-agent) |
| 4 | Load assertion (D4) + `hc doctor` smoke test (D8) | 8 | medium | DONE |
| 5 | Delivery/idle | 7 | medium | DONE — SCOPE NARROWED (operator, D13) |
| 6 | Lifecycle: `prime-agent stop` in cleanup + general orphan check for all harnesses (D5) | - | medium, **touches all harnesses** | POSTPONED (operator) |
| 7 | Docs: `README.md`, `wiki/README.md`, file-identity asymmetry | 9 | low | IN PROGRESS |
| 8 | Dual-transport MCP for hc-mcp + harnesswiki (bearer-token identity) | - | large | POSTPONED (operator) |

Phase 3 is the risky one: it is new executable-code generation, it is the only place a silent
failure can produce a healthy-looking but toolless agent, and it is where the security surface
lives. Phase 4 exists specifically to make phase 3 fail loudly.

Phase 6 is deliberately last and deliberately general: the orphan problem is not
prime-agent-specific, and retrofitting it after `cleanup`/`save`/`restore` grow a prime-agent
branch is worse than doing it once for every harness.

### Deferred, pending evidence
- **families vs. teams.** Measure real usage over the next few days across the operator's two
  projects that run both hierarchies, then decide deprecate/delete/keep. Explicitly do **not**
  thread `prime_agent` through `family_id`/`parent_session` beyond what the enum requires until
  that lands, so a dead concept is not given a new consumer.
