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

## What it is

`trio-mcp` connects Codex (Desktop & CLI), Antigravity (IDE & CLI), and Claude Code so any one of them can act as your main controller (for example, driving everything right from Codex Desktop) and invoke the other two as subagents inside their own native harnesses. It runs directly on the official local accounts you already signed in to—no API keys, no third-party proxies.

## Why

In practice, each vendor's harness fits its own models best—pulling a model out into a generic wrapper often degrades how well it works. Many multi-agent tools also leave questions around transparency and credential safety. `trio-mcp` stays small, local, and fully auditable without touching your credentials or routing traffic through middlemen, refined through everyday real-world use:

- **All three harnesses (desktop or terminal as controller), minimal context overhead**: Connects `codex`, `claude`, and `agy` through 5 MCP tools and 19 parameters—combining Codex's rigor, Claude's taste, and Gemini's creativity in one setup. Tool calls return concise summaries and save full final responses to Markdown, keeping the host context lean.
  > A workflow that works really well in daily practice: **Gemini (`agy`) as the main driver, Claude Code for planning & design taste, and Codex for heavy coding & independent review**—or drive everything right from Codex Desktop or Claude Code. Any of the three can control the other two.
- **Concurrent cross-harness calls with full native capabilities**: Launch multiple isolated Git worktree workers in parallel without stripping each harness's built-in tools. For instance, when Codex Desktop or Antigravity asks Claude Code to draft a plan, Claude can still use its own `WebSearch` and `WebFetch` tools to look up live docs and inspect files.
- **Continuous subagent conversations**: Follow up in the same native session via `trio_reply`, or omit `message` to retry eligible failed, timed-out, or empty runs in a fresh session.
- **Automatic cache & worktree cleanup**: With `auto_gc = true` on by default, each dispatch clears temporary directories from finished runs and worktrees applied over 24 hours ago whose patch still matches. Run `trio gc` anytime for broader cleanup.
- **AI-friendly install**: Just hand the install doc URL to your AI and let it set everything up.

## Quick start

### Option 1: Let your AI install it

Paste this into **Codex (Desktop / CLI)**, **Antigravity (IDE / CLI)**, or **Claude Code** (Windows / macOS / Linux):

```text
Read https://github.com/lbt81957/trio-mcp/blob/main/docs/ai-install.md and follow its steps to install, verify, and register trio-mcp for me, then report the results.
```

### Option 2: Install manually

You need Python 3.11+, `git`, and at least two of `claude`, `codex`, `agy` installed and signed in.

```bash
uv tool install git+https://github.com/lbt81957/trio-mcp.git
trio doctor                            # git + CLI login status
trio setup-mcp                         # dry run: prints what would be registered
trio setup-mcp --target all --apply    # or --target claude | codex | antigravity
```

`--apply` registers the `trio` MCP server with each host:

| Host | Registration |
| :--- | :--- |
| Claude Code | `claude mcp add -s user trio -- <trio_exe> mcp` |
| Codex (Desktop / CLI) | `codex mcp add trio -- <trio_exe> mcp` (shared by Codex Desktop & CLI) |
| Antigravity (IDE / CLI) | adds `mcpServers.trio` to `~/.gemini/config/mcp_config.json` |

Reload the host after registering the server or updating `trio`. The [AI install guide](docs/ai-install.md) also covers installation into a venv.

## MCP tools

| Tool | Parameters | Use |
| :--- | :--- | :--- |
| `trio_ask` | `prompt`, `to`, `review`, `repo_path` | Ask a read-only question or review a worker diff or files. |
| `trio_dispatch` | `prompt`, `to`, `worktree`, `accept_cmd`, `repo_path` | Delegate edits from the current checkout, with an optional host check. |
| `trio_reply` | `conv_id`, `message`, `repo_path` | Continue in the original mode. Omit the message to retry an eligible run. |
| `trio_status` | `conv_id`, `wait_sec`, `full`, `repo_path` | Check one conversation or list the latest ten and agent availability. |
| `trio_apply` | `conv_id`, `include_ignored`, `repo_path` | Apply a worktree patch and optionally copy matching ignored outputs. |

```python
trio_ask("Check for regressions in export", review="wrk_ab12cd34")
trio_dispatch("Add CSV export", accept_cmd=["python", "-m", "pytest"])
trio_reply("wrk_ab12cd34", "Handle empty input too")
trio_status("wrk_ab12cd34", wait_sec=30, full=True)
trio_apply("wrk_ab12cd34", include_ignored=["results/**"])
```

- **Routing & repo path**: The default harness is `codex`; pass `to="claude"` or `to="agy"` to choose a peer. Relative paths are resolved against `repo_path`—when omitted or `"."`, `trio` uses the single Git root from MCP workspace roots (asking for an explicit `repo_path` if multiple Git roots exist), else `TRIO_DEFAULT_REPO`, else the Git root of the server's working directory (refusing unrelated non-git directories). Explicit subdirectories inside a Git repo normalize to its top level, and responses return that path in `repo`.
- **Independent review**: `review` accepts a single ID or path, a list of IDs and paths, or `[]` for the repository diff. It returns `PASS`, `REVISE`, or `UNKNOWN`.
- **Lean, non-blocking waits**: Ask, dispatch, and reply wait up to 50 seconds by default. If the worker is still running, use the returned `wait_cmd` in a background shell, stop it with `cancel_cmd`, or poll `trio_status` for up to 110 seconds. Status returns a short summary (plus log tails for failed or empty runs); pass `full=True` for the saved response and diff details, or read the Markdown file at `response_path`.
- **Isolated snapshots & acceptance**: Dispatch starts from tracked edits and non-ignored untracked files within a 200 MB budget, warning on skipped files or concurrent in-place dispatches (`worktree=False`). `accept_cmd` runs directly in the worker directory with the original repository's `.venv` or `venv` on `PATH` when available; a failed check adds `acceptance_failed` and a warning while preserving the worker's status and patch.
- **Safe retries**: Calling `trio_reply` without a message replays the original prompt in a fresh session after eligible failures, timeouts, or empty responses (worktree retries require a verified clean diff and unchanged worktree; in-place dispatches are eligible after `host_limit` when trio verifies nothing changed).

## Configuration

Set defaults in `~/.trio-mcp/roles.toml` or `<repo>/.trio/roles.toml`. Repository values override user values. Run `trio roles` to see the effective profiles.

```toml
sync_wait_sec = 50
auto_gc = true

[ask.agy]
effort = "medium"
timeout_sec = 600

[review.codex]
effort = "high"

[dispatch.codex]
effort = "xhigh"
timeout_sec = 1800
```

Use `[ask.<harness>]`, `[review.<harness>]` and `[dispatch.<harness>]` for `effort`, `timeout_sec` and optional `model`. Effort is optional: when omitted, each native CLI uses its own default. Antigravity read-only turns use an isolated scratch directory automatically. `.trio/context.md` is prepended to each prompt when present.

Under `[dispatch]` or `[dispatch.<harness>]`, set `allow_unsandboxed_write = false` to disable unsandboxed Windows writes, or `extra_read_dirs` for direct Claude file-tool reads. Set `[dispatch] snapshot_max_mb` to change the snapshot budget, or `[acceptance] cmd` to set the default host check.

## Housekeeping

Dispatch starts a short cleanup pass for temporary directories of finished runs and worktrees applied more than 24 hours ago whose patch still matches. Set `auto_gc = false` to disable it.

Use `trio gc --repo PATH` to preview broader cleanup, and add `--apply` to run it. Cleanup is limited to this repository's `.trio` state. `trio cleanup` handles individual worktrees, and `trio doctor --json` reports disk usage. Keep pytest's base temp directory outside worker worktrees.

## CLI

Use `trio cancel ID` to stop a running worker; `TRIO_DEFAULT_REPO` sets the fallback repository for MCP hosts without workspace roots.

Use `trio review --file PATH --baseline-dir PATH` to compare files against a baseline, `trio wait ID` to wait for completion, and `trio diff ID` to inspect a worktree. Use `trio apply ID --include-ignored GLOB --overwrite-ignored` when differing ignored destination files should be replaced.

## Development

From the repository root, run `python -m pytest -q`. For a read-only checkout, set `TRIO_TEST_TMPDIR` to a directory writable by the sandbox. Pytest uses it for default capture, test repositories, and subprocess temporary files.

---

Built and refined through daily real-world use—issues, PRs, and feedback are always welcome, and if you find `trio-mcp` useful, consider giving it a Star.

[AI install guide](docs/ai-install.md) · [简体中文](README.zh-CN.md) · [MIT License](LICENSE)
