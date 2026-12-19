---
name: trio
description: Delegate work, get a second opinion or review changes across Claude Code, Codex and Antigravity with Trio. 适用于跨模型协作、独立审查和委派修改。
---

Use the peer the user names. Otherwise run `trio preferences` once before delegating and choose a peer for each task. Keep preferences local. Never pass them to workers.

Run from the target repository. Submit independent jobs once, keep the IDs and continue other work.

```sh
trio ask claude "Evaluate the study design" --file plan.md
trio dispatch codex "Fix CSV quoting" --snapshot working
trio review gemini --target wrk_ID
trio reply conv_ID "Check empty inputs too"
trio result ID1 ID2
```

- Peers are `claude`, `codex`, `gemini` and `agy-claude`. For Antigravity consultations, supply files with `--file`. Omit `--target` to review the current diff.
- Use one background listener per job when the host supports completion notices (`trio wait ID --compact` in Claude Code Bash with `run_in_background=true`). Otherwise check results together when needed. Never loop on status, sleep between checks or wait in a foreground shell.
- With MCP, set `to` on `trio_ask` or `trio_dispatch`. Use `task="review"` for diffs. `trio_status(conv_id=[...])` returns a snapshot. On `running`, keep the ID. On `busy`, defer the operation. Avoid duplicate submissions.
- Start with the preview. If needed, search `response_path` or read relevant sections. Request the full text of one ID only when necessary (`--response-only` or MCP `response_only=true`).
- Inspect warnings, checks and `trio diff ID` before applying authorized changes with `trio apply ID`.
