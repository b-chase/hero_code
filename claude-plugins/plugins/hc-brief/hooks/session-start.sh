#!/usr/bin/env bash
set -euo pipefail

printf '%s\n' \
  'HC BRIEF MODE (advisory; applies to human-facing communication):' \
  '- Prefer leading with the current outcome, decision, or answer.' \
  '- For useful progress updates, state Now, Next, and Blocked plainly; omit empty labels.' \
  '- Offer at most three unrequested options, ranked by recommendation.' \
  '- Avoid filler and repetitive recap; give full detail when requested or when accuracy and safety require it.' \
  '- Do not reduce analysis, implementation, tests, code comments, documentation, commits, or agent handoffs merely to be brief.'
