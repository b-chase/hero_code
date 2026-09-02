---
name: test-hygiene
description: Audit a test suite for tests that do not earn their place, and clean them up safely. Use when a suite feels bloated, when tests pass but fail to catch regressions, when reviewing agent-written tests, or when the user asks to prune, audit, consolidate, or assess the value of tests. Distinguishes restatement tests from tests that constrain emergent behavior, measures yield with a throwaway mutation probe, and requires per-batch human sign-off before deleting anything.
---

# Test Audit

Agent-written suites accumulate tests that restate the code they cover. They
pass forever, they are never wrong, and they catch nothing. Meanwhile the
behavior that actually breaks — old data meeting new code, races, cross-module
seams — often has no coverage at all.

This skill separates those two populations and cleans up the first without
touching the second.

## The principle

> **A test earns its place only if it constrains something you cannot verify by
> reading the code under test.**

Single-function semantics are verified by reading the function. Emergent
behavior is not. That is the whole test.

## Earns its place

- **Temporal** — old on-disk data meeting new code. Migrations, schema
  upgrades, legacy cursor/state formats. The input is a historical artifact
  that is not visible anywhere in the current source.
- **Concurrency** — races, in-flight upgrades, a stale process writing while a
  new one reads.
- **Cross-component seams** — behavior at the boundary between two mechanisms,
  especially off-by-one and ordering at a handoff.
- **Third-party contracts** — an assumption about an external API's field
  names or return shape. The test is the only record that someone verified it.
- **Security invariants** — file modes, credential scrubbing, escaping of
  interpolated values. These regress silently and are invisible in review.
- **Emergent numeric or algorithmic behavior** — properties of a computation
  that are not obvious from its implementation.

## Does not earn its place

- **Restatement.** Asserts a single function does what reading it already
  shows. Adding a field to the code silently leaves the test blind to it.
- **Hardcoded count against a hardcoded collection.** `assert len(TOOLS) == 9`
  where `TOOLS` is a literal tuple. Fails on every legitimate addition, catches
  nothing.
- **Absence of the deprecated.** Asserting removed or inert machinery stays
  inert. Nobody is going to reintroduce it.
- **String-in-generated-output**, unless it pins a third-party contract. Most
  of these restate the generator.
- **Tests for unreferenced code.** If the module has zero importers, no test on
  it can catch anything. Delete the module.

## Worse than useless: misleading tests

A test whose name or docstring promises a stronger guarantee than its
assertions check is worse than no test — it manufactures confidence.

Real example: a guard named `..._rejects_a_token_env_value` whose
implementation was `if "token" in key.lower()` — substring matching on the
*key name*, not the value. The test fed it a key literally containing "token",
so it exercised exactly the weak path while its name claimed value inspection.
A key like `HC_TEAM_SECRET` holding a live credential passed straight through.

When you find one: **cut the test and fix the guard.** Do not just rename it.

## Method, in order

**1. Delete source overbuild first.** Tests leave with their features, and this
is the cheapest reduction. Look for modules with zero importers, event types
never emitted in any data file, validations that guard states the code makes
impossible, and features shipped with tests but never called. Fixing the source
deletes whole test files for free.

**2. Mechanical sweep.** Grep for the syntactic anti-patterns:

```bash
grep -rn "assert len(.*) == [0-9]" tests/          # count vs literal
grep -rln "def test_" tests/ | xargs grep -l "in body\|in rendered"
```

Expect low yield. Most weak tests are syntactically identical to good ones.

**3. Mutation probe.** The only step that measures yield rather than opinion.
See `references/mutation-probe.md`. **One-time diagnostic — delete the script
when done.** Do not install it, schedule it, or wire it into CI.

**4. Judgment audit, in batches of ten.** Two questions per test, both required.
The second overrides the first.

> **Q1.** What silently ships if this test is deleted?
> **Q2.** Would I catch that by reading the function under test?
> **If Q2 is yes → CUT, however severe the consequence.**

Q1 alone produces all-KEEP batches, because any test can be assigned a
frightening outcome. "A missing guard lets a duplicate name clobber the home
session" is severity, not emergence, and severity is inadmissible. Assume
restatement by default and look for the reason it isn't.

**WEAK / MARGINAL must resolve before the batch ships; the default is CUT.**
Two ways out: defend on Q2 grounds only, or propose a consolidation that
clears the bar and mark the tests it replaces as CUT. A third of a file left
undecided gives the owner nothing to act on.

**5. Consolidate rather than delete** where one invariant is tested shallowly
across many modules. A single test enumerating every write site beats six
per-module assertions covering a fraction of them.

## Hard rules

- **Never cut by count or ratio.** Test count is a shadow of source size, not a
  quality signal. A thin ratio can hide a bloated codebase; a thick one can be
  a well-tested small one.
- **Never build test-quality machinery.** No lint, no scorer, no coverage gate,
  no CI check. Cleaning up over-engineering by building a framework is the
  failure this skill exists to correct.
- **Never invent a coverage threshold.** Report measurements as evidence. A
  target number is only admissible if the requester set it.
- **Human sign-off per batch.** Present ten with verdicts and wait. Do not
  mass-delete, and do not proceed to the next batch unprompted.
- **Deleting a test requires naming what it protected.** If the answer is
  "nothing," say so explicitly; that is the justification.
- **A fix does not imply a test.** Driving a test to fail before the fix proves
  the fix works — that is verification, and it is necessary. *Keeping* the test
  afterwards is a separate decision that must clear Q2 on its own. Most will
  not. "I fixed something, so I add a test" is a reflex, and it is how a suite
  meant to shrink instead grows.
- **State the running aggregate in every report**, leading: *"Task: remove
  tests. Flagged: N. Added: 0."* Scope drift is never visible at the decision
  level — every individual step looks defensible — and only shows up in the
  total. An audit that has added more tests than it flagged has failed, and
  without the running number nobody notices until someone asks how it is going.
- **Flag, do not delete.** Produce the list; the owner approves it. Removing
  even an obviously worthless test without sign-off substitutes your judgment
  for theirs on their codebase.

## Reporting

Per batch: the ten verdicts with one failure scenario each, and a running
count. At the end: what was deleted, what was consolidated, what was left
alone, and — separately — any *source* defects the audit exposed. The audit
usually finds more wrong with the code than with the tests.
