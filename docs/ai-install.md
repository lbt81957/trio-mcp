# trio-mcp AI Install Runbook

**Goal**: Install `trio-mcp`, verify official CLI login status, register the `trio` stdio MCP server on the active host(s), and prove it works with a one-turn smoke test.

**Success criteria**:
- `trio doctor --json` returns exit code `0` and `"ok": true` (Git + at least two of `claude`, `codex`, `agy` are `OK`).
- `trio` is registered in the host's MCP config and exposes all 8 tools (`trio_roles`, `trio_ask`, `trio_reply`, `trio_dispatch`, `trio_review`, `trio_status`, `trio_retry`, `trio_cleanup`).
- A smoke test via `trio ask --json` exits `0` with `turn.ok == true` and `turn.response_text` containing `TRIO_SMOKE_OK`.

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

### Step 6 — Set Codex MCP Tool Timeout
- **RUN**: If registering for Codex, inspect `~/.codex/config.toml` under the `[mcp_servers.trio]` table created by `codex mcp add`.
- **ACTION**: Append `tool_timeout_sec = 900` inside that existing `[mcp_servers.trio]` section (do NOT duplicate the header or hardcode another machine's executable path):
  ```toml
  tool_timeout_sec = 900
  ```
- **EXPECT**: `[mcp_servers.trio]` preserves `command` / `args` from `setup-mcp` and has `tool_timeout_sec = 900` (preventing Codex from timing out sync `trio_ask` / `trio_review` calls; `trio_dispatch` already defaults to `background=true` in MCP).

### Step 7 — Smoke Test Peer Relay
- **RUN**: Pick a healthy harness other than the current host (e.g., inside Claude Code, test `codex` or `agy`):
  ```bash
  trio ask "Reply with exactly TRIO_SMOKE_OK" --to <peer> --clean --repo <git-repo-path> --json
  ```
- **EXPECT**: Exit code `0`, JSON has `turn.ok == true` and `turn.response_text` contains `TRIO_SMOKE_OK`.
- **IF FAIL**: Read `<repo>/.trio/logs/ask_*.stderr.log` and report the exact error.

### Step 8 — Reload & Verify Tool Discovery
- **ACTION**: Ask the user to reload or open a new chat in `<host>`, then verify all 8 MCP tools appear:
  `trio_roles`, `trio_ask`, `trio_reply`, `trio_dispatch`, `trio_review`, `trio_status`, `trio_retry`, `trio_cleanup`.

### Step 9 — Final Report Template
Report concisely using this structure:
```text
trio-mcp version : ...
Doctor summary   : git=..., claude=..., codex=..., agy=...
Registered hosts : ...
Smoke test       : <peer> -> turn.ok=true/false
Next step        : Reload / open a new chat in <host> to activate the 7 trio_* MCP tools.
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
| Host times out on `trio_ask` / `trio_review` | Client MCP tool timeout < 120s | Set `tool_timeout_sec = 900` in `~/.codex/config.toml`; use `trio_dispatch(background=true)` for coding |
| `agy` fails with auth / `NO_AUTH` | Antigravity IDE not signed in | Sign in via Antigravity IDE; `trio` already strips `ANTIGRAVITY_*` env vars in child processes |
| `error_code: "permission_denied"` on Windows dispatch | Native Windows Claude Code lacks OS write sandbox | Use default `role="coder"` (`codex`), run in WSL2, or use CLI `--allow-unsandboxed-write` |
| Background worker stuck in `running` | Host rebooted or worker killed | Run `trio status` — dead PIDs are updated to `status="failed"` with `orphaned` noted in `error` |
| `trio cleanup` refuses to delete | Dirty files or unmerged commits ahead of `base_sha` & `HEAD` | Merge or inspect via `trio diff <wrk_id>`, then pass `--force` (`force=true`) to discard |
