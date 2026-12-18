# Install and verify Trio

Install the requested Skill, MCP server or both. Leave unrelated settings and project files alone. Keep existing sign-ins, model preferences and disabled peers. If authentication is missing, report the affected client and let the user sign in.

## 1. Install the CLI

Check `python --version` (3.11+), `git --version` and the availability of `uv` or `pip`. Use the requested source. For the upstream repository, run the following command.

```bash
uv tool install git+https://github.com/lbt81957/trio-mcp.git
```

For a local checkout, use `uv tool install <local-path>` or create a virtual environment in the checkout.

- Windows PowerShell uses `python -m venv .venv` followed by `.\.venv\Scripts\pip.exe install -e .`.
- macOS and Linux use `python3 -m venv .venv` followed by `./.venv/bin/pip install -e .`.

Check `trio version` and `trio doctor --json`. If necessary, use the executable under `.venv/Scripts` or `.venv/bin`. On Windows, set `PYTHONIOENCODING=utf-8` if console encoding fails. A healthy installation reports `"ok": true` and exit code zero, with Git and at least two signed-in clients among `claude`, `codex` and `agy`. Resolve failed checks before invoking a peer. The package requires `mcp>=2.0,<3`.

## 2. Install the Skill if requested

Choose the target host (`claude`, `codex`, `antigravity` or `all`). Make sure the host can run `trio` from PATH. Preview the destination, then install.

```bash
trio setup-skill --target <host>
trio setup-skill --target <host> --apply
```

On upgrades, refresh existing copies of the Skill so they use the current commands. Use `--force` only when the user requested replacement of a different copy. Open a fresh session and confirm the host discovers the Skill.

Check `trio preferences` locally. It returns the [built-in preferences](../README.md#how-trio-divides-work) unless `~/.trio-mcp/preferences.md` overrides them. No personal file is required. Avoid copying private preferences into a report or a test prompt.

## 3. Register MCP if requested

Preview with `trio setup-mcp --target <host>`. Inspect the existing entry using `claude mcp list`, `codex mcp list` or `~/.gemini/config/mcp_config.json`. Confirm before replacing a different existing `trio` entry. Run `trio setup-mcp --target <host> --apply` to register.

| Host | Expected registration |
|---|---|
| Antigravity | `mcpServers.trio` in `~/.gemini/config/mcp_config.json` |
| Claude Code | `claude mcp add -s user trio -- <trio_exe> mcp` |
| Codex | `codex mcp add trio -- <trio_exe> mcp` |

Registration preserves the host’s own tool timeout. Worker timeouts are independent. MCP launches do not wait for workers or send elapsed-time progress. Git, file access and patch application can take time, and the host may show its own timer. Trio ignores legacy `sync_wait_sec` and `dispatch_wait_sec` settings.

## 4. Verify a request

Choose an enabled peer whose client passed `trio doctor`. Prefer a different client from the host. Both the CLI peer argument and MCP `to` accept `claude`, `codex`, `gemini` and `agy-claude`. The older CLI `--to` option names a client directly (`claude`, `codex` or `agy`). Do not mix selectors. An existing `enabled = false` under `[roles.second_opinion]` disables `gemini`, and the same setting under `[roles.design]` disables `agy-claude`.

For the CLI smoke test, substitute a peer name and a Git repository path. Keep the returned `conv_id` and use it to check the result later.

```bash
trio ask <peer> "Reply with exactly TRIO_SMOKE_OK" --repo "<repo-path>"
```

For either test, continue other work while the job runs. For completion notices, run `trio wait <id> --compact --repo "<repo-path>"` only in a notification-capable host background shell. Avoid polling and foreground sleeps. Check the CLI result with `trio result <id> --repo "<repo-path>"`. Expect `status="done"` and `TRIO_SMOKE_OK` in the summary. If the test fails, check the relevant `<repo>/.trio/logs/ask_*.stderr.log` and report the error.

If MCP was registered, reload the host and verify that all five [MCP tools](../README.md#mcp-tools) are visible. Use the tools loaded in the host for this check.

1. Call `trio_status(repo_path="<repo-path>")` to verify the repository and available settings.
2. Call `trio_ask(to="<peer>", prompt="Reply with exactly TRIO_SMOKE_OK", repo_path="<repo-path>")`.
3. If the job is running, keep its `conv_id`. Later, read the current state once with `trio_status(conv_id="<id>", repo_path="<repo-path>")`.
4. Confirm `status="done"` and `TRIO_SMOKE_OK` in the summary. Report missing tools or request failures separately from CLI results.

Report the installed version, healthy clients, requested integrations, tests performed and any remaining issue.

## Uninstall / Rollback

Use `trio setup-skill` to locate installed Trio skills and remove only the copies you installed.

- Antigravity: remove `"trio"` from `~/.gemini/config/mcp_config.json`.
- Claude Code: `claude mcp remove -s user trio`
- Codex: `codex mcp remove trio`
- Remove CLI: `uv tool uninstall trio-mcp` or delete the `.venv` folder (and remove its `Scripts`/`bin` entry from `PATH`).

## Troubleshooting

| Symptom | Likely Cause | Fix |
|---|---|---|
| `trio: command not found` | `.venv/Scripts` (or `bin`) not in `PATH` | Use full path to `.venv/Scripts/trio.exe` or add it to `PATH` |
| `trio_status` rejects `wait_sec` | An older client still sends the removed argument | Reload the host and omit the argument entirely, even if its value is zero |
| `error_code="busy"` | Another operation holds a database or worktree lock | Check the ID or recent runs later. Avoid resubmitting automatically |
| `agy` fails with auth / `NO_AUTH` | Antigravity IDE not signed in | Sign in via Antigravity IDE. `trio` already strips `ANTIGRAVITY_*` env vars in child processes |
| `error_code: "permission_denied"` on Windows dispatch | Direct Claude/agy writes were explicitly disabled. Their native Windows CLIs have no OS write sandbox | Direct writes are allowed by default with a warning. Check `[dispatch]` and `[dispatch.<harness>]` in `roles.toml`. Set `allow_unsandboxed_write = false` to opt out. Use Codex or WSL2 when OS write isolation is required. |
| Background worker stuck in `running` | Host rebooted or worker killed | Use `trio cancel ID` to stop a live worker. `trio status` shows dead PIDs as `status="failed"` with `orphaned` noted in `error` |
| `trio cleanup` refuses to delete | Dirty files or unmerged commits ahead of `base_sha` & `HEAD` | Merge or inspect via `trio diff <wrk_id>`, then pass `--force` to discard |
| Repository state uses too much disk space | Finished runs and old worktrees remain | Preview local cleanup with `trio gc --repo PATH`, then add `--apply` to execute it |
