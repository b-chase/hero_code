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

## Security

- Keep subprocess execution argv-based.
- Do not add shell-string command templates unless there is a concrete need
  and tests cover quoting edge cases.
