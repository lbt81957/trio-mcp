<div align="center">

# trio-mcp

**Claude Code, OpenAI Codex and Google Antigravity call each other over MCP.**<br/>
It uses the CLIs you already have installed and signed in. No API keys, no proxies.

[![Claude Code](https://img.shields.io/badge/Claude_Code-claude-D97757?style=flat-square)](https://docs.anthropic.com/en/docs/claude-code)
[![OpenAI Codex](https://img.shields.io/badge/OpenAI_Codex-codex-10A37F?style=flat-square)](https://developers.openai.com/codex/cli)
[![Google Antigravity](https://img.shields.io/badge/Antigravity-agy-4285F4?style=flat-square)](https://antigravity.google)
[![MCP Tools](https://img.shields.io/badge/MCP-stdio_%C2%B7_5_Tools-1F2937?style=flat-square)](#mcp-tools)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-6B7280?style=flat-square)](LICENSE)

English · [简体中文](README.zh-CN.md)

</div>

## Why

Coding tasks start in an isolated Git worktree by default. A fresh reviewer can inspect the diff before you bring it back.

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

Reload the host after registering the server or updating trio. The [AI install guide](docs/ai-install.md) also covers installation into a venv.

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

The default harness is `codex`. Use `to="claude"` or `to="agy"` to choose a peer. Paths are relative to `repo_path`, which defaults to the Git top level of the first MCP host workspace root inside a repository, falls back to the server's current directory, and is reported as an absolute repository path in `repo`. Review accepts a single ID or path, a list of IDs and paths, or `[]` for the repository diff. It returns `PASS`, `REVISE` or `UNKNOWN` and advises human review after two consecutive `REVISE` verdicts for the same target.

Ask, dispatch and reply wait up to 50 seconds by default. If the worker is still running, use the returned `wait_cmd` in a background shell, or use `trio_status` with a wait of up to 110 seconds. Status normally shows a short summary and includes log tails for failed or empty runs. Use `full=True` for the saved response and diff details. `response_path` points to the saved Markdown.

Dispatch starts from tracked edits and non-ignored untracked files within a 200 MB budget. It warns about skipped files and about concurrent in-place dispatches if you set `worktree=False`. Acceptance runs directly in the worker directory with the original repository's `.venv` or `venv` on PATH when available. A failed check adds `acceptance_failed` and a warning while preserving the worker's status and patch.

A reply without a message replays the original prompt in a fresh session after eligible failures, timeouts or empty responses. Worktree retries require a verified clean diff and an unchanged worktree. An in-place dispatch is eligible after `host_limit` if trio verified that the run changed nothing.

## Configuration

Set defaults in `~/.trio-mcp/roles.toml` or `<repo>/.trio/roles.toml`. Repository values override user values. Run `trio roles` to see the effective profiles.

```toml
sync_wait_sec = 50
auto_gc = true

[ask.agy]
effort = "medium"
timeout_sec = 600
clean_context = true

[review.codex]
effort = "high"

[dispatch.codex]
effort = "xhigh"
timeout_sec = 1800
```

Use `[ask.<harness>]`, `[review.<harness>]` and `[dispatch.<harness>]` for `effort`, `timeout_sec` and optional `model`. Read-only modes also accept `clean_context`. Claude and Codex asks default to high effort. `.trio/context.md` is prepended to each prompt when present.

Under `[dispatch]` or `[dispatch.<harness>]`, set `write_mode = "blocks"` to use read-only file blocks, `allow_unsandboxed_write = false` to disable unsandboxed Windows writes, or `extra_read_dirs` for direct Claude file-tool reads. The CLI also exposes these controls. Set `[dispatch] snapshot_max_mb` to change the snapshot budget, or `[acceptance] cmd` to set the default host check.

## Housekeeping

Dispatch starts a short cleanup pass for temporary directories of finished runs and worktrees applied more than 24 hours ago whose patch still matches. Set `auto_gc = false` to disable it.

Use `trio gc --repo PATH` to preview broader cleanup, and add `--apply` to run it. `--external` includes old harness sessions recorded for the repository. `trio cleanup` handles individual worktrees, and `trio doctor --json` reports disk usage. Keep pytest's base temp directory outside worker worktrees.

## CLI

Use `trio review --file PATH --baseline-dir PATH` to compare files against a baseline, `trio wait ID` to wait for completion, and `trio diff ID` to inspect a worktree. Use `trio apply ID --include-ignored GLOB --overwrite-ignored` when differing ignored destination files should be replaced.

---

[AI install guide](docs/ai-install.md) · [简体中文](README.zh-CN.md) · [MIT License](LICENSE)

## Development

From the repository root, run `python -m pytest -q`. For a read-only checkout, set `TRIO_TEST_TMPDIR` to a directory writable by the sandbox. Pytest uses it for default capture, test repositories, and subprocess temporary files.
