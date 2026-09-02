# HC Team pilot

HC Team is a narrow, event-sourced coordination lane for several HC agents in
one project. It does not replace pairwise conversations and it is not a general
forum or kanban UI. The first pilot proves one machine-checkable flow:

```
card + waiting edge → artifact pin → supervisor verification
                    → durable notification → one logical consumption
```

## Safety and durability contract

- `hcd` is the only writer. Clients submit authenticated intents over a
  same-user Unix socket; a missing broker is a loud mutation failure.
- The canonical SQLite event table is append-only and carries global and
  per-project hash chains. Materialized tables are rebuilt from those events.
- Actor instances and bearer tokens rotate on session recreation, while a
  project-scoped context lineage preserves ownership and inbox continuity.
  Plain tokens live only in mode-`0600` credential files and never enter agent
  command lines, pane directives, events, logs, snapshots, or MCP results.
- Notifications are passive by default. An `active_eligible` item can inject a
  short pane hint only after two stable observations at least 400 ms apart,
  with the tmux session detached, the composer provably empty, and the harness
  provably idle. Any unknown signal fails closed and retains the durable badge.
- Tmux delivery is not called exactly-once. HC guarantees one logical
  consumption and no blind directive reinjection: an uncertain submission
  becomes `ambiguous` and stays available through `team_inbox`.
- Pilot verification runs only deterministic file-digest and Git-commit
  comparisons in the broker environment. A changed Git head, boot identity,
  mount namespace, or runtime fingerprint makes the attempt `stale` rather
  than silently accepting evidence produced in a different environment.
  Arbitrary agent-supplied commands,
  resource automation, general threads, Mobile Agent routes, delegated
  workers, and startup/compact board injection are out of scope.

## Operator workflow

Restart `hcd` once after upgrading so it owns the broker socket:

```sh
hc daemon stop
hc daemon start
```

Register the current Git project and its participants. Actor registration
writes each secret to a protected file and prints only the file path and public
identity fields.

```sh
hc team project register
hc team actor register builder --harness codex
hc team actor register reviewer --harness claude --class verifier --role verifier
```

Future HC-launched sessions in a registered Git project receive a fresh actor
credential automatically. The credential file path—not the token—is placed in
the harness environment so `hc-mcp` can connect to the broker.

Create and inspect the narrow workflow:

```sh
hc team create \
  --title "Produce generated/report.json" \
  --producer builder --waiter reviewer \
  --predicate-kind digest_compare --ref generated/report.json

hc team pin CARD_ID \
  --kind file_digest --ref generated/report.json --digest SHA256

hc team verify ARTIFACT_PIN_ID
hc team inbox
hc team consume LOGICAL_ID
hc team status
```

Use `--wake active_eligible` on `hc team create` only when a verified
resolution should be allowed to produce a safe-boundary pane hint. The default
`--wake passive` never inspects or writes the target pane.

Integrity and recovery commands:

```sh
hc team verify-ledger
hc team checkpoint
hc team rebuild
```

`rebuild` deletes only materialized HC Team projections, replays the immutable
events, and fails if the canonical before/after snapshots are not byte
identical. It never modifies project files or external processes.

## Agent tools

HC exposes four compact reads/writes through the existing MCP server:

- `team_inbox`: unresolved items for the caller's context lineage;
- `team_snapshot`: counts only, not a full board dump;
- `work_update`: a typed `working|waiting|question|completion_claim`
  declaration, kept distinct from watcher observation;
- `team_action`: `create`, `pin`, `verify`, `consume`, `reopen`, `cancel`, or
  `checkpoint` with a typed broker-validated payload.

The tools are available through the normal harness-specific MCP spelling for
Codex, Claude Code, OpenCode, and Antigravity. A client cannot select another
lineage merely by passing its ID; broker authentication remains authoritative.

## Current pilot limits

- One card has exactly one machine-checkable waiting edge.
- File predicates use project-relative paths that cannot escape the registered
  root. Commit verification checks that the pinned commit exists in the
  registered repository.
- Leases and entitlements are schema-backed and testable, but HC does not yet
  stop jobs, allocate hardware, or automatically transfer a contested lease.
- Claude and Antigravity pane adapters remain fail-closed for any prompt/status
  rendering they do not recognize.
