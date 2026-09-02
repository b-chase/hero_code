# hc-hygiene

Skills for auditing and removing work that does not earn its place.

Each skill is invoked explicitly. There are no hooks, no background processes,
and no state files — these are diagnostics you reach for, not machinery that
runs on its own.

| Skill | Purpose |
| --- | --- |
| [test-audit](skills/test-audit/SKILL.md) | Separate tests that constrain behavior from tests that restate code, and clean up the second. |

## Why these exist

Agent-written code accumulates two things faster than a human would produce
them: artifacts nobody asked for, and tests that assert the code says what it
says. Both pass review easily. Neither is visible in a line count.

These skills encode the distinction between work that constrains something and
work that merely exists.

## Shared rules

Every skill here follows the same constraints, because the failure mode being
corrected is over-building:

- **No machinery.** No lint, no scorer, no CI gate, no scheduled check. A
  diagnostic script is written, used once, and deleted.
- **No invented limits.** Coverage percentages, size thresholds, and survival
  rates are reported as evidence, never set as targets. A limit is admissible
  only when the requester set it, a technical contract imposes it, or it was
  derived from measurement.
- **Human sign-off in batches.** Findings are presented in small groups and
  wait for a decision. Nothing is mass-deleted.
- **Deletion requires naming what was lost.** If the answer is "nothing," that
  is the justification — but it has to be said out loud.

## Planned

Future hygiene skills, in rough priority order:

- **gate-audit** — find unrequested enforcement machinery (freezes, hash gates,
  provenance checks, readiness assertions) that blocks work nobody asked to
  have blocked, including the bypasses layered on top of it.
- **dead-code-audit** — unreferenced modules, features shipped but never
  invoked, event types never emitted, validations guarding impossible states.
- **legacy-support-audit** — half-finished compatibility layers, dual schemas,
  and migrations kept alive for callers that no longer exist.
