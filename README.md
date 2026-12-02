<div align="center">

# trio-mcp

**Claude Code, OpenAI Codex and Google Antigravity call each other over MCP.**<br/>
It uses the CLIs you already have installed and signed in. No API keys, no proxies.

[![Claude Code](https://img.shields.io/badge/Claude_Code-claude-D97757?style=flat-square)](https://docs.anthropic.com/en/docs/claude-code)
[![OpenAI Codex](https://img.shields.io/badge/OpenAI_Codex-codex-10A37F?style=flat-square)](https://developers.openai.com/codex/cli)
[![Google Antigravity](https://img.shields.io/badge/Antigravity-agy-4285F4?style=flat-square)](https://antigravity.google)
[![MCP Tools](https://img.shields.io/badge/MCP-stdio_%C2%B7_8_Tools-1F2937?style=flat-square)](#mcp-tools)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-6B7280?style=flat-square)](LICENSE)

English · [简体中文](README.zh-CN.md)

</div>

## Why

- **One orchestrator with specialist peers.** The CLI you are working in acts as the lead. It can ask `agy` (Gemini) for unbiased strategy, ask `claude` for architecture, and hand implementation to `codex`.
- **Isolated background jobs.** Each coding task gets its own `git worktree` on branch `trio/<id>`, and the call returns right away. You check on it later, so long jobs are not killed by the host's tool-call timeout.
- **Zero-context cross review.** A new read-only reviewer reads the diff and replies `PASS` or `REVISE` on its first line. If that line is missing, the verdict is `UNKNOWN`. After two `REVISE` verdicts in a row on the same target, trio advises handing the decision to a human.

```mermaid
flowchart LR
    H["Orchestrator<br/>claude · codex · agy"] -->|stdio MCP| T["trio-mcp"]
    T -->|"trio_ask · read-only"| S["strategist · agy"]
    T -->|"trio_ask · read-only"| A["architect · claude"]
    T -->|"trio_dispatch · worktree"| C["coder · codex"]
    T -->|"trio_review · zero-context"| R["reviewer · codex"]
```

## Quick start

You need Python 3.11+, `git`, and at least two of `claude`, `codex`, `agy` installed and signed in.

```bash
uv tool install git+https://github.com/lbt81957/trio-mcp.git
trio doctor                            # git + CLI login status
trio setup-mcp                         # dry run: prints what would be registered
trio setup-mcp --target all --apply    # or --target claude | codex | antigravity
```

`--apply` registers the `trio` stdio server with each host:

| Host | Registration |
| :--- | :--- |
| Claude Code | `claude mcp add -s user trio -- <trio_exe> mcp` |
| Codex | `codex mcp add trio -- <trio_exe> mcp` |
| Antigravity | adds `mcpServers.trio` to `~/.gemini/config/mcp_config.json` |

For Codex, also add `tool_timeout_sec = 900` under `[mcp_servers.trio]` in `~/.codex/config.toml`. Otherwise Codex may cut off synchronous `trio_ask` and `trio_review` calls. Reload the host, then give it a plain request:

> Ask the strategist for clearer names for the export API. Then have a coder implement it with pytest tests, get it reviewed, and summarize the diff for me.

What happens:

1. `trio_ask(role="strategist")` runs `agy` read-only in an empty scratch directory. It can't see your code, so the prompt has to include any context it needs.
2. `trio_dispatch(role="coder")` starts `codex` in a new worktree in the background and returns a `wrk_…` ID.
3. `trio_status(conv_id=..., wait_sec=600)` waits for the job. `trio_review(target_conv_id=...)` then reviews that worktree's diff.
4. You check the diff, commit in the worktree, run `git merge trio/<wrk_id>`, and finish with `trio_cleanup`.

You can also have an agent install trio for you. Send it: `Read https://github.com/lbt81957/trio-mcp/blob/main/docs/ai-install.md and follow Step 0 to Step 9 to install, register and verify trio-mcp.` The same guide covers installing into a venv without `uv`.

## MCP tools

| Tool | Purpose |
| :--- | :--- |
| `trio_ask` | Ask a peer a read-only question (default role `strategist`). |
| `trio_reply` | Continue a session by `conv_id`, e.g. to ask a worker for further changes. |
| `trio_dispatch` | Run a coding task in an isolated worktree (runs in the background by default). |
| `trio_review` | Zero-context review of the repo diff, or of a worker's worktree via `target_conv_id`. |
| `trio_status` | List recent jobs, or inspect one with `wait_sec` (up to 600), `tail_lines`, `full`, `include_diff`. |
| `trio_retry` | Re-run a failed or timed-out job from its saved prompt. The new ID is linked by `retry_of`. |
| `trio_cleanup` | Remove a finished worker's worktree and branch. |
| `trio_roles` | Show the active role presets after TOML overrides. |

Statuses are `queued`, `running`, `done`, `failed` and `timeout`. A single-job lookup also returns `resumable`, plus a `response_path` that points to the full reply saved as Markdown. If a job times out, trio keeps whatever the agent had already written. Every tool except `trio_retry` also has a CLI command (`trio ask`, `trio dispatch --bg`, `trio status`, …). The CLI adds `trio doctor`, `trio setup-mcp` and `trio diff <wrk_id>`.

## Roles

| Role | Harness | Runs as | Effort | Timeout |
| :--- | :--- | :--- | :--- | :--- |
| `strategist` | `agy` | read-only, empty scratch dir | `medium` | 600 s |
| `architect` | `claude` | read-only, repo root | `high` | 1800 s |
| `reviewer` | `codex` | read-only, fresh session | `high` | 1800 s |
| `coder` | `codex` | `workspace-write`, own worktree | `xhigh` | 1800 s |

trio does not hard-code any model IDs. Each CLI uses the model it is already configured with. Any call can override `to`, `effort` and `timeout_sec`.

- **Overrides:** `~/.trio-mcp/roles.toml`, then `<repo>/.trio/roles.toml`. Later files win. Check the merged result with `trio_roles`.
- **Shared context:** if `.trio/context.md` exists, trio puts it at the start of every agent prompt, including the strategist's.

## Safety model

- `ask` and `review` always run read-only. Only `dispatch` writes, and by default it writes inside its own worktree.
- All state lives under `<repo>/.trio/`, which gets its own `.gitignore` (`*`) so `git status` stays clean. Each worker's `TMP`/`TEMP`/`TMPDIR` points to `.trio/tmp/<conv_id>/`.
- On native Windows, `claude` and `agy` have no OS write sandbox, so trio refuses write dispatch to them unless you opt in. You can opt in for one call with `allow_unsandboxed_write=True` (CLI: `--allow-unsandboxed-write`), or for a harness with `[harnesses.<name>] allow_unsandboxed_write = true` in `.trio/roles.toml`. An opted-in agent runs with your user permissions and can touch files outside the worktree.
- `trio_cleanup` won't delete a worktree that has uncommitted files or unmerged commits unless you pass `force=True`.
- trio only launches CLIs that are already installed and signed in. It never logs in for you and never forwards credentials.

---

[AI install guide](docs/ai-install.md) · [简体中文](README.zh-CN.md) · [MIT License](LICENSE)
