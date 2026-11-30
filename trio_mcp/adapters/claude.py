"""Claude Code CLI adapter (read-only consultation and session resume)."""

from __future__ import annotations

import json
from pathlib import Path

from trio_mcp.adapters.base import AdapterHealth, TurnResult
from trio_mcp.adapters.process import resolve_cli_command, run_cli_subprocess


class ClaudeAdapter:
    name = "claude"

    def health_check(self) -> AdapterHealth:
        ver_argv, bin_path = resolve_cli_command("claude", ["--version"])
        if not ver_argv:
            return AdapterHealth(name=self.name, installed=False, auth_detail="claude binary not found in PATH")

        ver_res = run_cli_subprocess(argv=ver_argv, cwd=Path.cwd(), timeout_sec=15)
        version = ver_res.stdout.strip().splitlines()[0] if ver_res.stdout.strip() else None

        auth_argv, _ = resolve_cli_command("claude", ["auth", "status"])
        auth_res = run_cli_subprocess(argv=auth_argv, cwd=Path.cwd(), timeout_sec=15)
        authenticated = False
        auth_detail = auth_res.stderr.strip() or auth_res.stdout.strip()
        try:
            payload = json.loads(auth_res.stdout)
            authenticated = bool(payload.get("loggedIn"))
            sub = payload.get("subscriptionType") or payload.get("authMethod") or ""
            auth_detail = f"loggedIn={authenticated} ({sub})"
        except json.JSONDecodeError:
            pass

        return AdapterHealth(
            name=self.name,
            installed=True,
            binary_path=bin_path,
            version=version,
            authenticated=authenticated,
            auth_detail=auth_detail,
        )

    def run_turn(
        self,
        *,
        prompt: str,
        cwd: Path,
        sandbox: str = "read-only",
        session_id: str | None = None,
        model: str | None = None,
        effort: str | None = "high",
        logs_dir: Path,
        run_id: str,
        timeout_sec: int = 300,
    ) -> TurnResult:
        """Run or resume a persistent Claude Code session."""
        args = ["-p", "--output-format", "json"]
        if sandbox == "read-only":
            args.extend(["--permission-mode", "plan", "--tools", "Read,Grep,Glob"])
        else:
            args.extend(["--permission-mode", "acceptEdits"])
        if effort:
            args.extend(["--effort", effort])
        if model:
            args.extend(["--model", model])
        if session_id:
            args.extend(["--resume", session_id])

        argv, _ = resolve_cli_command("claude", args)
        if not argv:
            return TurnResult(
                adapter_name=self.name,
                ok=False,
                raw_error="claude binary not found",
            )

        res = run_cli_subprocess(
            argv=argv,
            cwd=cwd,
            stdin_text=prompt,
            timeout_sec=timeout_sec,
            logs_dir=logs_dir,
            run_id=run_id,
        )

        if res.returncode != 0:
            return TurnResult(
                adapter_name=self.name,
                ok=False,
                model=model,
                session_id=session_id,
                raw_error=f"claude exited {res.returncode}: {(res.stderr or res.stdout)[:500]}",
                duration_sec=res.duration_sec,
                stdout_log=str(res.stdout_log) if res.stdout_log else None,
                stderr_log=str(res.stderr_log) if res.stderr_log else None,
            )

        try:
            outer = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            return TurnResult(
                adapter_name=self.name,
                ok=False,
                model=model,
                session_id=session_id,
                raw_error=f"Failed to parse claude JSON output: {exc}",
                duration_sec=res.duration_sec,
                stdout_log=str(res.stdout_log) if res.stdout_log else None,
                stderr_log=str(res.stderr_log) if res.stderr_log else None,
            )

        model_usage = outer.get("modelUsage") or {}
        observed_model = next(iter(model_usage.keys()), None) or model
        is_error = bool(outer.get("is_error"))
        result_text = str(outer.get("result", "")).strip()

        return TurnResult(
            adapter_name=self.name,
            ok=not is_error,
            model=observed_model,
            session_id=outer.get("session_id") or session_id,
            response_text=result_text,
            raw_error=(result_text[:500] if is_error else None),
            duration_sec=res.duration_sec,
            stdout_log=str(res.stdout_log) if res.stdout_log else None,
            stderr_log=str(res.stderr_log) if res.stderr_log else None,
            usage=model_usage,
        )
