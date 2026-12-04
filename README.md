<div align="center">

# trio-mcp

**Claude Code, OpenAI Codex and Google Antigravity call each other over MCP.**<br/>
It uses the CLIs you already have installed and signed in. No API keys, no proxies.

[![Claude Code](https://img.shields.io/badge/Claude_Code-claude-D97757?style=flat-square)](https://docs.anthropic.com/en/docs/claude-code)
[![OpenAI Codex](https://img.shields.io/badge/OpenAI_Codex-codex-10A37F?style=flat-square)](https://developers.openai.com/codex/cli)
[![Google Antigravity](https://img.shields.io/badge/Antigravity-agy-4285F4?style=flat-square)](https://antigravity.google)
[![MCP Tools](https://img.shields.io/badge/MCP-stdio_%C2%B7_9_Tools-1F2937?style=flat-square)](#mcp-tools)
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
3. Poll with `trio_status(conv_id=..., wait_sec=110)` until the job finishes. `trio_review(target_conv_id=...)` then reviews that worktree's diff.
4. Check the diff and bring the worker changes back with `trio_apply(conv_id=...)`. Once you verify the applied changes, remove the worker's copy with `trio_cleanup(force=True)`.

You can also have an agent install trio for you. Send it: `Read https://github.com/lbt81957/trio-mcp/blob/main/docs/ai-install.md and follow Step 0 to Step 9 to install, register and verify trio-mcp.` The same guide covers installing into a venv without `uv`.

## MCP tools

| Tool | Purpose |
| :--- | :--- |
| `trio_ask` | Ask a peer a read-only question (default role `strategist`). |
| `trio_reply` | Continue a session by `conv_id`, e.g. to ask a worker for further changes. |
| `trio_dispatch` | Start a background worktree job. Options include `snapshot`, `write_set`, `write_mode` and `accept_cmd`. |
| `trio_review` | Review the repo diff, a worker via `target_conv_id`, or explicit `files` with an optional `baseline_dir`. |
| `trio_status` | Inspect a job with `wait_sec` (up to 110 seconds per call), `tail_lines`, `full` and `include_diff`. Shows write violations and host acceptance results. |
| `trio_apply` | Three-way merge in a temporary index, then install files with rollback on failure. Preserves the caller's index. |
| `trio_retry` | Replay the saved prompt of an eligible failed, timed-out, or empty job. The new ID is linked by `retry_of`. |
| `trio_cleanup` | Remove a finished worker's worktree and branch. |
| `trio_roles` | Show the active role presets after TOML overrides and the harnesses' web capabilities. |

Statuses are `queued`, `running`, `done`, `failed` and `timeout`. A single-job lookup also returns `resumable`, plus a `response_path` that points to the full reply saved as Markdown. If a job times out, trio keeps whatever the agent had already written. Every tool except `trio_retry` also has a CLI command (`trio ask`, `trio dispatch --bg`, `trio status`, …). The CLI adds `trio doctor`, `trio setup-mcp` and `trio diff <wrk_id>`.

- An empty reply from a successful CLI turn produces `empty_response` for an ask or a worktree dispatch with a verified clean diff. An in-place dispatch (`worktree=false`) finishes as `done` with an `empty_response_unverified` entry in `warnings`, including the exit code and output tails.
- Dispatch retries require a verified clean saved diff and a current worktree that matches its recorded base, including the Git index and non-ignored untracked files. For in-place dispatch, inspect the checkout and submit a new job for the remaining work.
- `snapshot="working"` includes tracked edits and non-ignored untracked files within a 200 MB budget. It lists skipped files in `snapshot_skipped_paths` and starts diffs after the snapshot commit. Set `[dispatch] snapshot_max_mb` or `TRIO_SNAPSHOT_MAX_MB` to change the budget.
- `write_set` takes preferred repo-relative globs. Use `**` for nested directories. Status lists violations and warns about overlapping in-place runs.
- `accept_cmd` or `[acceptance] cmd` takes an argument array such as `["python", "-m", "pytest"]` or a shell-quoted string. Trio resolves the executable outside the worker directory and runs it directly with a cleaned environment. For worktree jobs, it checks the original repository root for `.venv` then `venv`. If it finds an environment with `Scripts/python.exe` on Windows or `bin/python` on POSIX, it sets `VIRTUAL_ENV` and puts that environment's executables first on `PATH`.
- Status records the acceptance exit code and last 50 lines. A nonzero exit or acceptance timeout sets `error_code=acceptance_failed` and adds a warning and summary prefix while retaining the worker's status. `trio_apply` can still deliver the patch and reports the warning.
- Harness usage or quota limits fail the turn with `error_code=host_limit` and any reset hint. After the limit resets, `trio_retry` starts a fresh session. In-place dispatches (`worktree=False`) qualify when trio verified the checkout had no changes from the limited turn.
- Use `trio_apply(include_ignored=["results/**"])` or `trio apply WRK_ID --include-ignored 'results/**'` to copy matching Git-ignored files after the patch succeeds. The CLI flag is repeatable. The result lists copied, identical, and refused outputs. Differing destination files require `overwrite_ignored=True` or `--overwrite-ignored`, and the worker's write set still applies.
- Run the `wait_cmd` returned by a background dispatch or reply in a background Bash process to receive the result on exit. You can also run `trio wait <conv_id> [--repo PATH] [--timeout SEC] [--interval SEC] [--json]`. Defaults are the current directory, 3600 seconds, and a 3-second poll interval. Exit codes are 0 for success, 1 for worker or acceptance failure, 2 for a wait timeout, and 3 for an unknown ID or repository.
- Restart the MCP host after updating trio to refresh tool schemas. Server defaults come from `[dispatch] allow_unsandboxed_write` and `[status] include_diff` / `full` in `.trio/roles.toml`, or `TRIO_ALLOW_UNSANDBOXED_WRITE`, `TRIO_INCLUDE_DIFF` and `TRIO_FULL`. Explicit arguments override environment variables, which override TOML.

## Housekeeping

- Run `trio gc --repo PATH` or `trio_gc(repo_path=PATH)` to preview reclaimable worktrees, logs, responses, and temporary directories. Use `--apply` or `apply=True` to delete. The default age threshold is seven days (`--older-than-days` / `older_than_days`). Active runs are kept, and worktrees with unapplied changes require `--include-unapplied` / `include_unapplied=True`. Use `--prune-db` / `prune_db=True` to remove old records after their artifacts are gone.
- Add `--external` or `external=True` to include Codex, Claude, and agy session files matching IDs recorded for expired conversations in this repo. Applying GC makes reclaimed sessions unavailable to `trio_reply`. Use `--external` with `--prune-db` to reclaim files before dropping their session IDs.
- Successful apply records the patch and leaves the worktree available for GC or explicit cleanup. Run `trio doctor --repo PATH --json` for the size of each `.trio` subdirectory. GC previews show file sizes and estimate database savings only after compaction.
- Worker worktrees use Git's repository-local excludes for common Python and pytest artifacts. Keep pytest's base temp directory outside the worktree. The worker already provides an isolated temporary directory.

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

- Windows permits direct Claude and Antigravity writes by default and shows a sandbox warning. Set `allow_unsandboxed_write=False` or `[harnesses.<name>] allow_unsandboxed_write = false` to opt out. Direct dispatch uses the harness's normal hooks and settings.
- Direct Claude dispatch auto-approves Bash and accepts edits in the working directory. Supply `extra_read_dirs` (CLI `--extra-read-dir`, repeatable) to grant file-tool reads from absolute local directories. Claude's editing tools deny edits there. Bash still runs with the worker's OS permissions.
- `write_mode="blocks"` runs read-only, suppresses workspace hooks and plugins, and applies returned UTF-8 files. Git-ignored block outputs are included with a warning. Concurrent caller edits stop the batch.
- Dispatch warns about write-set violations. Patch delivery requires `allow_outside=True` for outside-set files, always blocks reserved `.git` and `.trio` paths and unsafe links, and rolls back on failure.
- Host acceptance launches an executable directly. On timeout, Windows stops the Job Object tree and POSIX stops the original process group. A POSIX child that starts a new session can survive.
- Dispatch uses its own worktree by default. Trio stores state and per-worker temporary files under `.trio/`. Use `force=True` to clean up a worktree after you have preserved its edits.
- Clean-context agy asks can create temporary files inside their conversation's scratch directory. Failed agy turns report denied actions when available and reference the CLI log under `.trio/logs/`.

---

[AI install guide](docs/ai-install.md) · [简体中文](README.zh-CN.md) · [MIT License](LICENSE)

## Development

From the repository root, run `python -m pytest -q`. For a read-only checkout, set `TRIO_TEST_TMPDIR` to a directory writable by the sandbox. Pytest uses it for default capture, test repositories, and subprocess temporary files.
