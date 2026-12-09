# trio-mcp AI Install Runbook

**Goal**: Install `trio-mcp`, verify official CLI login status, register the `trio` stdio MCP server on the active host(s), and prove it works with a one-turn smoke test.

**Success criteria**:
- `trio doctor --json` returns exit code `0` and `"ok": true` (Git + at least two of `claude`, `codex`, `agy` are `OK`).
- `trio` is registered in the host's MCP config and exposes the five [MCP tools](../README.md#mcp-tools).
- The host loads all five MCP tools; a smoke test through its loaded `trio_ask` tool completes with `status="done"` and a response containing `TRIO_SMOKE_OK`.

**Guardrails**:
- NEVER run `login` or auth flows on the user's behalf; only report `NO_AUTH` / `MISSING` and ask the user to sign in manually.
- NEVER modify project files other than installing `trio-mcp` and updating the documented MCP config files.
- Always preview with `trio setup-mcp` first; ask the user before overwriting an existing `"trio"` MCP entry.
- Stop and report immediately on any `IF FAIL -> STOP` step.

---

### Step 0 — Detect Environment
- **RUN**: Check OS, `python --version` (>= 3.11), `git --version`, and whether `uv` or `pip` is available. Confirm the `trio-mcp` local path or repo URL provided by the user.
- **EXPECT**: Python >= 3.11 and `git` are present.
- **IF FAIL**: Python < 3.11 or `git` missing -> **STOP** and ask the user to install them first.

### Step 1 — Install `trio-mcp`
- **RUN** (choose one):
  - **Recommended (`uv`)**:
    ```bash
    uv tool install git+https://github.com/lbt81957/trio-mcp.git
    ```
    (Or `uv tool install <local-path>` if installing from a local clone.)
  - **Local venv fallback (inside `trio-mcp` directory)**:
    - Windows PowerShell: `python -m venv .venv; .\.venv\Scripts\pip.exe install -e .`
    - macOS / Linux: `python3 -m venv .venv && ./.venv/bin/pip install -e .`
- **EXPECT**: `trio version` (or `.venv\Scripts\trio.exe version` / `./.venv/bin/trio version` if venv is not yet in `PATH`) outputs `trio-mcp 0.1.0` (or current version).
- **IF FAIL**: Check `requires-python >= 3.11` and dependency resolution (`mcp>=2.0,<3`). If blocked, **STOP** and report the error.

### Step 2 — Check Official CLIs (`doctor`)
- **RUN**: `trio doctor --json` (set `PYTHONIOENCODING=utf-8` on Windows if needed; use full `.venv` path if not in `PATH`).
- **EXPECT**: Exit code `0` and JSON `"ok": true` (`git` is `OK`, and >= 2 of `claude`, `codex`, `agy` are `OK`).
- **IF FAIL**: `NO_AUTH` or `MISSING` -> do **NOT** log in yourself. Report which CLI needs manual sign-in (`claude auth login`, `codex login`, or Antigravity IDE sign-in) and **STOP** if fewer than 2 harnesses are `OK`.

### Step 3 — Identify Active Host(s)
- **RUN**: Identify the active host (`claude`, `codex`, `antigravity`, or `all` if the user wants all installed harnesses bridged).
- **EXPECT**: Target resolved to one of `{antigravity, claude, codex, all}`.

### Step 4 — Preview MCP Registration (Dry Run)
- **RUN**: `trio setup-mcp --target <host>` (never mutates files).
- **EXPECT**: Exact executable path and target config snippet / CLI commands printed cleanly.
- **CHECK**: Inspect existing MCP configs (`~/.gemini/config/mcp_config.json`, `claude mcp list`, `codex mcp list`). If `"trio"` already exists and points elsewhere, ask the user before overwriting.

### Step 5 — Apply MCP Registration
- **RUN**: `trio setup-mcp --target <host> --apply`
- **EXPECT**:
  - Antigravity writes `mcpServers.trio` in `~/.gemini/config/mcp_config.json`.
  - Claude Code runs `claude mcp add -s user trio -- <trio_exe> mcp`.
  - Codex runs `codex mcp add trio -- <trio_exe> mcp`.
- **IF FAIL**: Report the exact CLI error or config path and **STOP**.

### Step 6 — Check the Host Tool Timeout
Ask, dispatch and reply wait up to 50 seconds by default. For hosts with a shorter timeout, set `sync_wait_sec` in trio's TOML. For hosts that use long status waits, give the tool call enough time for the requested wait (up to 110 seconds).

For Codex, use `trio_status(wait_sec=45)` to stay within its default 60-second `tool_timeout_sec`. Longer status waits remain available up to 110 seconds. To allow them, optionally set this in Codex's `config.toml`:

```toml
[mcp_servers.trio]
tool_timeout_sec = 180
```

Configuration is layered from `~/.trio-mcp/roles.toml` and `<repo>/.trio/roles.toml`. Optional `model`, `effort`, and `timeout_sec` settings live under `[ask.<harness>]`, `[review.<harness>]`, or `[dispatch.<harness>]`. Omit `effort` to use the native CLI default. Use `trio roles` to inspect defaults.

### Step 7 — Smoke Test Peer Relay
- **RUN**: Pick a healthy harness other than the current host (e.g., inside Claude Code, test `codex` or `agy`):
  ```bash
  trio ask "Reply with exactly TRIO_SMOKE_OK" --to <peer> --repo <git-repo-path> --json
  ```
- **EXPECT**: Exit code `0`, JSON has `turn.ok == true` and `turn.response_text` contains `TRIO_SMOKE_OK`.
- **IF FAIL**: Read `<repo>/.trio/logs/ask_*.stderr.log` and report the exact error.

### Step 8 — Reload & Verify Tool Discovery
- **ACTION**: Reload the host or open a new chat, then inspect its loaded tools for all five [MCP tools](../README.md#mcp-tools).
- **RUN THROUGH THE HOST'S MCP TOOLS**: Call `trio_status(repo_path="<repo-path>")`, then `trio_ask(prompt="Reply with exactly TRIO_SMOKE_OK", to="<healthy-peer>", repo_path="<repo-path>")`. If queued or running, use `wait_cmd` in the indicated `command_shell` or poll `trio_status(conv_id="<id>", wait_sec=45, repo_path="<repo-path>")` until terminal (use `wait_sec=45` for Codex with its default timeout). Use `cancel_cmd` in the same shell, or `trio cancel ID --repo <repo-path>`, to stop the run.
- **EXPECT**: Status reports the intended repository and available agents; the ask completes with `status="done"` and `summary` (or `last_response` from `full=true` status) containing `TRIO_SMOKE_OK`.
- **IF FAIL**: Missing tools, connection errors, or a failed smoke test -> **STOP** and report the host error. The Step 7 CLI smoke test alone does not verify host registration or tool loading.

### Step 9 — Final Report Template
Report concisely using this structure:
```text
trio-mcp version : ...
Doctor summary   : git=..., claude=..., codex=..., agy=...
Registered hosts : ...
Host MCP test    : five tools loaded; <peer> -> status=done/failed
Next step        : Ready, or the exact unresolved host/tool error.
```

---

## Uninstall / Rollback

- Antigravity: remove `"trio"` from `~/.gemini/config/mcp_config.json`.
- Claude Code: `claude mcp remove -s user trio`
- Codex: `codex mcp remove trio`
- Remove CLI: `uv tool uninstall trio-mcp` or delete the `.venv` folder (and remove its `Scripts`/`bin` entry from `PATH`).

## Troubleshooting

| Symptom | Likely Cause | Fix |
|---|---|---|
| `trio: command not found` | `.venv/Scripts` (or `bin`) not in `PATH` | Use full path to `.venv/Scripts/trio.exe` or add it to `PATH` |
| Host times out waiting for a worker | The host timeout is shorter than the wait | Reduce `sync_wait_sec` for launches or `wait_sec` for status |
| `agy` fails with auth / `NO_AUTH` | Antigravity IDE not signed in | Sign in via Antigravity IDE; `trio` already strips `ANTIGRAVITY_*` env vars in child processes |
| `error_code: "permission_denied"` on Windows dispatch | Direct Claude/agy writes were explicitly disabled; their native Windows CLIs have no OS write sandbox | Direct writes are allowed by default with a warning. Check `[dispatch]` and `[dispatch.<harness>]` in `roles.toml`; set `allow_unsandboxed_write = false` to opt out. Use Codex or WSL2 when OS write isolation is required. |
| Background worker stuck in `running` | Host rebooted or worker killed | Use `trio cancel ID` to stop a live worker. `trio status` shows dead PIDs as `status="failed"` with `orphaned` noted in `error` |
| `trio cleanup` refuses to delete | Dirty files or unmerged commits ahead of `base_sha` & `HEAD` | Merge or inspect via `trio diff <wrk_id>`, then pass `--force` to discard |
| Repository state uses too much disk space | Finished runs and old worktrees remain | Preview local cleanup with `trio gc --repo PATH`, then add `--apply` to execute it |
