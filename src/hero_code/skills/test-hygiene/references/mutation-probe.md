# Mutation probe

A throwaway measurement of whether a suite constrains behavior. It answers one
question: *if I break the code, does anything fail?*

This is a **one-time diagnostic**. Delete the script when the audit is done. Do
not install it, schedule it, or add it to CI — a permanent mutation harness is
exactly the kind of unrequested machinery this skill exists to remove.

## Safety first

Agents may be working in the repo concurrently, and the tree may hold
uncommitted work. **Do not mutate files in a live working tree.** Copy source
and tests to a scratch directory and symlink the heavy read-only assets:

```bash
rm -rf /tmp/mutprobe && mkdir -p /tmp/mutprobe
cp -r src tests pyproject.toml /tmp/mutprobe/
for d in corpora artifacts fixtures data; do
  [ -e "$d" ] && ln -s "$PWD/$d" "/tmp/mutprobe/$d"
done
```

Establish a green baseline in the scratch copy before mutating. Tests that
depend on the git repo, absolute paths, or network will fail there — exclude
them and note them; a test that only passes inside a git checkout is itself an
audit finding.

## Choosing mutations

Pick five to eight, in **live** code (verify importers exist first — mutating
dead code proves nothing). Favor semantically real changes over syntax noise:

- a comparison boundary: `<=` → `<`
- a threshold or tolerance: `1e-6` → `1e-1`
- a core formula constant: `/ 2.0` → `/ 2.5`
- a validation clause removed or weakened
- an early return inverted

Avoid mutations that are obviously fatal (deleting a return, breaking an
import). Those get caught by everything and tell you nothing.

## Running

Apply one mutation, run the **whole** suite, restore, repeat. The question is
whether *any* test catches it, so do not narrow to the module's own tests.

```bash
mut() {  # file, old, new, label
  f="$1"; cp "$f" /tmp/mut.bak
  python3 -c "
import sys; p,o,n=sys.argv[1:4]
s=open(p).read(); assert o in s, 'no match'
open(p,'w').write(s.replace(o,n,1))" "$f" "$2" "$3"
  printf "%-52s %s\n" "$4" "$(run_suite)"
  cp /tmp/mut.bak "$f"
}
```

Always restore from the backup, not from git — git restore would destroy any
uncommitted work if this is ever run outside a scratch copy.

## Reading the result

A surviving mutation has three possible causes, and they need different fixes:

1. **The code is dead.** Zero importers. → Delete the module, not add a test.
2. **The condition is unreachable.** A validation guarding a state the code
   makes impossible by construction. → Delete the validation.
3. **A genuine coverage hole.** Live, reachable code with no test constraining
   it. → This is the only case that calls for writing a test.

Always determine which before acting. Most survivors in agent-written code are
(1) or (2), and reflexively writing a test for them cements machinery that
should be deleted instead.

## Interpreting the rate

Report the raw result: *N of M mutations survived, and here is which cause each
one had.* Do not convert it to a score, a grade, or a target — a mutation
survival threshold is an invented limit, and a suite optimized against one will
grow tests that kill mutants without constraining anything real.
