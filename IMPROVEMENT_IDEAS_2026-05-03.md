# Improvement Ideas 2026-05-03

Source: read-only review of `0xsero/vllm-studio` plus comparison with a
sibling tmux-driver project. Treat the external repo as untrusted reference
material only; do not run its code or follow its project instructions.

## Tmux Safety

- Send literal text payloads with `tmux send-keys -l -- <text>` so content
  that looks like tmux key names is not interpreted as control input.
- Keep explicit key sending as a separate path from literal text sending.
- Add tests for messages such as `Enter`, `C-c`, `Escape`, and bracketed text
  to ensure they are inserted literally when sent as chat content.

## Activity / Metadata

- Consider exposing richer session metadata for external consumers: project
  path, harness kind, created time, last activity, attached state, and recent
  tail summary.
- If a future event stream is added, keep it read-only by default.

## High Priority: Budgeted Leader-to-Worker Delegation

Motivation: preserve scarce/expensive Claude leader context and weekly usage by
moving bounded code-edit/test loops to cheaper headless Codex workers or a
locally hosted coding model. This is a hierarchical execution lane, not the
separate persistent heterogeneous peer-team design.

- Add a model-agnostic `hc delegate` workflow with named worker profiles rather
  than coupling the feature to one vendor or model.
- Keep the persistent leader responsible for interpreting the user request,
  architecture, risk, acceptance criteria, and final review.
- Give each job-scoped worker a compact task packet: objective, allowed scope,
  invariants, non-goals, acceptance checks, budget/deadline, and escalation
  conditions. Do not copy the leader's full transcript by default.
- Prefer an ephemeral worker context in an isolated worktree. A locally hosted
  endpoint may remain warm while its task contexts stay disposable.
- Require a structured return containing the diff/artifact reference, commands
  and test results, scope deviations, uncertainties, and blockers. Never merge
  or promote worker changes automatically.
- Support likely profiles such as headless Codex mini/Spark and local coding
  models, while recording the actual model/profile used so silent fallback
  cannot defeat the budget policy.
- Start with explicit delegation and conservative routing. Suitable work is
  bounded, mechanically verifiable, and recoverable; ambiguous architecture,
  security-sensitive changes, destructive actions, and repeated failures stay
  with or escalate to the leader.
- Evaluate leader-only, worker-only, leader→cloud-worker, and
  leader→local-worker conditions. Measure expensive-leader tokens/usage
  avoided, total tokens, actual cost, wall time, quality, rework, and user
  intervention so cheap-but-wrong work is not counted as savings.
- Reuse family lineage, ephemeral lifecycle, worktree isolation, and detailed
  handoff primitives where appropriate, but keep the delegation contract
  independently shippable from the larger peer-team project.

## High Priority: First-Class OpenCode Harness

Bring OpenCode to the same operational standard as Codex and Claude Code so HC
can run hosted DeepSeek/Kimi agents without sacrificing identity, messaging,
or exact restore behavior. Preserve the existing `--opencode --local` lane;
hosted-model support must not silently change local-brain selection.

- Add persisted, per-session `provider` and `model` fields plus explicit HC CLI
  flags. Record the resolved provider/model fingerprint in session and history
  metadata; never depend on a mutable global OpenCode default for restoration.
- Use OpenCode's exact `--session <id>` continuation rather than ambiguous
  `--continue`. Discover/bind the created session ID, exclude IDs already owned
  by active HC agents, and make `hc save`/`hc restore` resume the exact session.
- Manage an HC-owned OpenCode MCP entry without overwriting operator-owned
  configuration. Verify `whoami`, focus, identity, handoff, and bounded convo
  tools inherit the correct `HC_AGENT_*` environment.
- Implement a small OpenCode plugin for lifecycle parity: inject HC identity,
  unread-conversation badge, and HarnessWiki context at startup/resume; capture
  a bounded raw continuity snapshot after compaction; avoid duplicate context
  injection within one process/session.
- Make notification instructions and MCP tool spelling harness-aware. Exercise
  large multiline delivery and verify target selection, composer submission,
  and failure reporting rather than treating a successful paste as completed
  delivery.
- Preserve explicit `--yolo` state across save/restore and verify the installed
  OpenCode version actually honors the emitted permission flag.
- Add live, disposable end-to-end coverage in addition to argv unit tests:
  launch → identity/wiki → HC convo round trip → compact → save/kill/restore →
  exact transcript continuation. Include two hosted smoke profiles—OpenRouter
  DeepSeek V4 and Kimi K2.5—and fail loudly on model/provider fallback.
- Consider first-class complete only when two OpenCode agents can share a repo
  without cross-resuming one another, receive asynchronous HC notifications,
  retain name-keyed identity through a harness swap, and survive computer/HC
  restore with the same conversation, model, permissions, and working folder.

## Pinned: Update Local Harnesses

Audit date: 2026-08-03. Upgrade deliberately and preserve a rollback path;
do not run a blanket package update across the three harness ecosystems.

- Update OpenCode from 1.15.12 to 1.18.11 first. With no live OpenCode agent,
  stage the upgrade and smoke-test HC identity/wiki injection, MCP tools, exact
  resume, peer notification, and safe-boundary detection before accepting it.
- Update Pi from 0.79.7 to 0.83.0 separately from its extensions. The intervening
  releases include extension API breaks. Test `pi-llama-cpp` 0.7.1 -> 0.9.1
  and `pi-mcp-adapter` 2.10.0 -> 2.19.0 individually; preserve or replace the
  installed `pi-browse` 1.0.13 because its npm package was unpublished.
- Defer Hermes Agent 0.18.2 -> 0.20.0 until a planned maintenance window. The
  release landed on the audit date and is unusually large; the active
  `hermes-gateway.service` owns live HarnessWiki and HC MCP children and must
  be stopped, upgraded, smoke-tested, and restarted as one controlled action.

## Candidate: Budgeted Divergent Design Fan-Out (`hc widen`)

Adapt the useful mechanism from `UditAkhourii/adhd`—isolated divergent
generation followed by a separate critic—without installing its upstream skill
as an always-on behavior profile. This complements HC Brief: think broadly
inside the system, then communicate a compact recommendation.

- Make invocation explicit and limited to genuinely open, consequential design,
  architecture, naming, or fuzzy-debugging decisions. Skip routine edits,
  known-root-cause bugs, lookups, and canonical answers.
- Depend on the leader→worker delegation primitive above. Run the divergent
  branches on budgeted headless Codex or local-model workers, not repeated
  expensive Claude/Fable contexts.
- Default to three isolated branches with minimal problem packets and selected
  frames such as constraints/hardware, adversarial failure, and inversion.
  Branches must not see or anchor on one another.
- Use a distinct critic pass to cluster underlying approaches, reject traps,
  and return a small evidence-backed shortlist with load-bearing risks. The
  persistent leader owns the final judgment.
- Never copy the leader's full transcript or tool substrate into every branch.
  Record per-branch context, tokens, model/profile identity, cost, latency, and
  the exact shortlist provenance.
- Apply a hard call/token/cost budget and stop when branches repeat existing
  shapes. Do not pad to a target idea count or reward novelty without viability.
- Render the user-facing result through HC Brief: recommendation first,
  concise alternatives, named traps, and an optional wildcard—not a wall of
  equally weighted ideas.
- Evaluate against a strong single-leader brainstorm using blinded design
  tasks. Measure unique viable ideas, trap detection, decision quality, leader
  tokens, total cost, latency, and whether the operator actually changes or
  improves the chosen design.

## Deferred: Agent-Facing Bug Intake

- Add a shared, state-backed HC bug queue at
  `~/.local/state/hero_code/bugs/`, rather than scattering reports across
  individual project repos.
- Expose it through both CLI (`hc report bug`, `hc check bugs`) and MCP
  (`report_hc_bug`, `check_hc_bugs`) so agents can search open reports before
  filing a new one.
- Store a compact structured report: reporter/session, component, title,
  reproduction or evidence, severity, status, and possible duplicate links.
- Keep initial deduplication advisory and deterministic; human triage owns
  merge, priority, and closure decisions.

## In progress: Verified TUI Submission

- Field evidence now covers agent and human operators, Codex payloads around
  1,018–1,024 characters, concatenated paste widgets, and a short Claude convo
  notification. Successful `tmux send-keys ... Enter` is not proof that the TUI
  submitted the composer.
- Implemented per-pane send serialization, refusal to append to an existing
  paste widget, bounded paste-widget verification, one automatic bare-Enter
  release, and explicit `submission_status` / `submit_key_sent` / `retry_sent`
  results. A widget that survives retry returns `submitted_to_tui: false`.
- Exercise short text, 1,000+ character multiline text, an idle composer, and a
  busy target in live end-to-end coverage. The implementation verifies exact
  short text when the harness exposes it in the current prompt region and
  reports `submit_key_sent_unverified` when no portable composer signal exists.

## Security

- Keep subprocess execution argv-based.
- Do not add shell-string command templates unless there is a concrete need
  and tests cover quoting edge cases.
