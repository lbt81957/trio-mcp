<div align="center">

# trio-mcp

**A lightweight bridge that lets Codex, Antigravity (`agy`), and Claude Code call each other as subagents.**

[![Claude Code](https://img.shields.io/badge/Claude_Code-claude-D97757?style=flat-square)](https://docs.anthropic.com/en/docs/claude-code)
[![OpenAI Codex](https://img.shields.io/badge/OpenAI_Codex-codex-10A37F?style=flat-square)](https://developers.openai.com/codex/cli)
[![Google Antigravity](https://img.shields.io/badge/Antigravity-agy-4285F4?style=flat-square)](https://antigravity.google)
[![MCP Tools](https://img.shields.io/badge/MCP-5_Tools-1F2937?style=flat-square)](#mcp-tools)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-6B7280?style=flat-square)](LICENSE)

English · [简体中文](README.zh-CN.md)

</div>

Trio connects Codex, Claude Code and Antigravity through their official local clients using your existing sign-ins. Start work from any of the three, keep working and collect answers when you need them. No extra API key is required.

## How Trio divides work

With the [Trio skill](trio_mcp/skills/trio/SKILL.md) installed, describe the work in your own words.

> Use Trio to check the experiment design, run the tests and get an independent review of the main findings.

Before delegating for the first time, the main model runs `trio preferences` and chooses a peer using these built-in preferences. An explicit request takes precedence.

| Name | Client and model | Preferred work |
|---|---|---|
| `claude` | Claude Code | First choice for quality-sensitive decisions, including architecture, experiment design and visual or quality assessment |
| `codex` | Codex | Detailed, high-volume tasks such as implementation, test runs and literature reviews |
| `gemini` | Gemini via Antigravity | Routine tasks, research, literature reviews and independent cross-checks alongside Codex |
| `agy-claude` | Claude via Antigravity | The same kinds of quality-sensitive tasks as Claude Code, using Antigravity’s quota |

The two Claude options keep separate sessions. Trio never switches between them automatically. Continue in the original session with `trio reply ID "Check empty input too"`.

To override the built-in preferences, write a few lines in `~/.trio-mcp/preferences.md`. These guide the main model and stay out of worker prompts. Direct CLI and MCP calls without a peer use configured defaults. Trio makes no extra model call to classify the prompt.

## Delegate work

Run these commands from the target repository. Questions are read-only. Edits use an isolated Git worktree by default.

```bash
trio ask "Find CSV export edge cases" --file src/export.py
trio dispatch codex "Fix CSV quoting" --snapshot working
```

Each launch returns an ID, for example `{"conv_id":"wrk_90abcdef","status":"running"}`. Keep the actual IDs and check several jobs together later.

```bash
trio result conv_12345678 wrk_90abcdef
```

Once the edits are ready, start an independent review with `trio review claude --target wrk_90abcdef`. Inspect the review and `trio diff wrk_90abcdef` before deciding whether to run `trio apply wrk_90abcdef`. CLI dispatch starts from HEAD unless you include local edits with `--snapshot working`.

**Upgrading the CLI?** `ask`, `dispatch`, `review` and `reply` start background jobs and return compact JSON. Existing `--bg` commands still work. `--json` controls output detail. Use `--sync --json` only for scripts that explicitly need to block until completion.

## Quick start

### Ask your AI to install Trio

Paste this into **Codex (Desktop / CLI)**, **Antigravity (IDE / CLI)**, or **Claude Code** (Windows / macOS / Linux):

```text
Read https://github.com/lbt81957/trio-mcp/blob/main/docs/ai-install.md and follow its steps to install and verify the Trio skill for me. Register MCP only if I request it. Report the results.
```

### Install manually

You need Python 3.11+, `git`, and at least two of `claude`, `codex`, `agy` installed and signed in.

```bash
uv tool install git+https://github.com/lbt81957/trio-mcp.git
trio doctor                            # git + CLI login status
trio setup-skill                       # preview skill locations
trio setup-skill --target all --apply   # or select claude, codex or antigravity
```

Make sure the host can find `trio` on PATH and start a fresh session after installation. For completion notices, run `trio wait ID --compact` only in a host background shell that supports notifications. In Claude Code use the Bash tool with `run_in_background=true`. Otherwise continue working and check `trio result ID` when needed. Avoid polling or sleeping in the foreground.

## Optional MCP registration

Preview with `trio setup-mcp` and register with `trio setup-mcp --target all --apply`. The skill and MCP work independently.

| Host | Registration |
| :--- | :--- |
| Claude Code | `claude mcp add -s user trio -- <trio_exe> mcp` |
| Codex (Desktop / CLI) | `codex mcp add trio -- <trio_exe> mcp` |
| Antigravity (IDE / CLI) | adds `mcpServers.trio` to `~/.gemini/config/mcp_config.json` |

Registration preserves host timeouts. Worker timeouts are independent. Reload the host after registering the server or updating `trio`. The [AI install guide](docs/ai-install.md) also covers installation into a venv.

## MCP tools

| Tool | Parameters | Use |
| :--- | :--- | :--- |
| `trio_ask` | `prompt`, `to`, `task`, `targets`, `repo_path` | Ask a read-only question or review a worker diff or files. |
| `trio_dispatch` | `prompt`, `to`, `worktree`, `accept_cmd`, `design_doc`, `repo_path` | Delegate edits or save a design document, with an optional host check. |
| `trio_reply` | `conv_id`, `message`, `repo_path` | Continue in the original mode. Omit the message to retry an eligible run. |
| `trio_status` | `conv_id`, `full`, `response_only`, `repo_path` | Read the current state of one or more jobs. Omit the ID for roles and recent runs. |
| `trio_apply` | `conv_id`, `include_ignored`, `repo_path` | Apply a worktree patch and optionally copy matching ignored outputs. |

Only `prompt` is required for `trio_ask`. Use `to` to name a peer and `task="review"` to request an independent review. The examples below are separate calls. Substitute actual IDs from earlier submissions.

```python
trio_ask(prompt="How should we handle quoting?")
trio_ask(to="agy-claude", prompt="Check the export plan", targets=["src/export.py", "README.md"])
trio_dispatch(to="codex", prompt="Add CSV export", accept_cmd=["python", "-m", "pytest"])
trio_status(conv_id=["conv_12345678", "wrk_ab12cd34"])
trio_ask(task="review", to="gemini", prompt="Check for regressions", targets="wrk_ab12cd34")
trio_reply(conv_id="wrk_ab12cd34", message="Handle empty input too")
trio_apply(conv_id="wrk_ab12cd34", include_ignored=["results/**"])
```

- **Supply context.** Use `targets` for up to 64,000 characters from repository files. Antigravity runs read-only tasks in an isolated scratch directory, so supply the files it needs.
- **Review changes.** Pass a worker ID, file path or list of both in `targets`. Omit it or use `[]` for the repository diff. The verdict is `PASS`, `REVISE` or `UNKNOWN`.
- **Choose a repository.** With `repo_path="."`, Trio uses the host's single Git root, then `TRIO_DEFAULT_REPO`, then the Git root of the server's working directory. Pass a path explicitly for multiple roots. Compact results include `repo` for explicit paths and errors.
- **Background work.** MCP launches never wait for a worker to finish or report elapsed time as progress. Local Git operations, file reads and patch application can still take time. Hosts may display their own timers.
- **Collect results.** `trio_status` reads the current state once. Pass a list of IDs for ordered `results`. Named jobs show `peer` in lists and details. For running jobs, `full=True` includes `cancel_cmd`. If you get `error_code="busy"`, check the ID or recent runs later. Avoid automatic resubmission.
- **Read longer answers.** CLI and MCP show the first 300 characters and `response_chars` for answers over 4,000 characters (6,000 for design, 600 per answer in a batch). If the Markdown copy matches the answer, search `response_path` or read just the relevant sections. Request `response_only=True` for one ID only when you need the entire answer. `full=True` also includes the answer alongside diagnostics.
- **Isolated snapshots and acceptance.** MCP dispatch starts from tracked edits and non-ignored untracked files within a 200 MB budget, warning on skipped files or concurrent in-place dispatches (`worktree=False`). `accept_cmd` runs directly in the worker directory with the original repository's `.venv` or `venv` on `PATH` when available. A failed check adds `acceptance_failed` and a warning while preserving the worker's status and patch.
- **Safe retries.** Calling `trio_reply` without a message replays the original prompt in a fresh session after eligible failures, timeouts, or empty responses. Worktree retries require a verified clean diff and unchanged worktree. In-place dispatches are eligible after `host_limit` when Trio verifies nothing changed.

## Configuration

The CLI peer name and MCP `to` accept `claude`, `codex`, `gemini` or `agy-claude`. The older CLI `--to` flag selects a client directly (`claude`, `codex` or `agy`). Use one selector per command.

Use `trio roles` to inspect the defaults. Existing CLI `--role` and MCP `task` values still work. The legacy `design` role defaults to Claude via Antigravity and no longer inserts architecture instructions. The `enabled` settings in `[roles.design]` and `[roles.second_opinion]` control `agy-claude` and `gemini` respectively. Both are on by default. Existing `enabled = false` settings still apply after an upgrade.

Only `~/.trio-mcp/roles.toml` can set a role's `backend`, `enabled` or `allow_design_doc`. Repository settings in `<repo>/.trio/roles.toml` can override model, effort and worker timeout.

**MCP upgrades.** Remove `wait_sec` from `trio_status` calls. Even zero fails validation. The server ignores old `sync_wait_sec` and `dispatch_wait_sec` settings and no longer returns `wait_cmd`.

```toml
auto_gc = true

[roles.design]
backend = "agy"
model = "claude-opus-5-5-high"
timeout_sec = 900
allow_design_doc = false

[roles.second_opinion]
model = "gemini-4-neon-high"
timeout_sec = 900
enabled = true

[review.codex]
effort = "high"

[dispatch.codex]
effort = "xhigh"
timeout_sec = 1800
```

Set `allow_design_doc = true` to use `trio_dispatch(prompt="Draft the plan", design_doc="docs/plan.md")`. The design backend runs read-only. Trio writes its final text into the worktree for inspection and application with `trio_apply`.

Unset role options inherit from `[ask.<backend>]`, `[review.<backend>]` or `[dispatch.<backend>]`. For Antigravity models with an effort suffix such as `-high`, set `effort` directly on the role if you want a separate effort flag. Trio includes `.trio/context.md` in each prompt when present.

Under `[dispatch]` or `[dispatch.<harness>]`, set `allow_unsandboxed_write = false` to disable unsandboxed Windows writes, or `extra_read_dirs` for direct Claude file-tool reads. Set `[dispatch] snapshot_max_mb` to change the snapshot budget, or `[acceptance] cmd` to set the default host check.

## Housekeeping

Dispatch starts a short cleanup pass for temporary directories of finished runs and worktrees applied more than 24 hours ago whose patch still matches. Set `auto_gc = false` to disable it.

Use `trio gc --repo PATH` to preview broader cleanup, and add `--apply` to run it. Cleanup is limited to this repository's `.trio` state. `trio cleanup` handles individual worktrees, and `trio doctor --json` reports disk usage. Keep pytest's base temp directory outside worker worktrees.

## CLI

Use `trio status` to recover recent IDs, `trio result ID...` to check answers and `trio cancel ID` to stop a running job. If the Markdown copy is unavailable, `trio result ID --response-only` retrieves the entire answer from SQLite.

Use `trio review --file PATH --baseline-dir PATH` to compare files against a baseline and `trio diff ID` to inspect a worktree. Use `trio apply ID --include-ignored GLOB --overwrite-ignored` when differing ignored destination files should be replaced. For an explicit blocking wait, `trio wait ID` prints human-readable output, `--compact` gives a short result and `--json` shows the full record.

## Development

From the repository root, run `python -m pytest -q`. For a read-only checkout, set `TRIO_TEST_TMPDIR` to a directory writable by the sandbox. Pytest uses it for default capture, test repositories, and subprocess temporary files.

---

Built and refined through daily real-world use—issues, PRs, and feedback are always welcome, and if you find `trio-mcp` useful, consider giving it a Star.

[AI install guide](docs/ai-install.md) · [简体中文](README.zh-CN.md) · [MIT License](LICENSE)
