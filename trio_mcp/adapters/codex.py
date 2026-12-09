"""OpenAI Codex CLI adapter (read-only consultation/review and sandboxed worker)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from trio_mcp.adapters.base import HOST_LIMIT, AdapterHealth, TurnResult, host_limit_error
from trio_mcp.adapters.process import resolve_cli_command, run_cli_subprocess


def _parse_codex_jsonl(stdout: str) -> tuple[str | None, str | None, dict[str, Any], list[str], str]:
    session_id: str | None = None
    observed_model: str | None = None
    usage: dict[str, Any] = {}
    messages: list[str] = []
    errors = []

    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "thread.started":
            session_id = ev.get("thread_id") or session_id
        if isinstance(ev.get("model"), str):
            observed_model = ev["model"]
        if ev.get("type") == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                messages.append(item["text"])
        if ev.get("type") == "turn.completed" and isinstance(ev.get("usage"), dict):
            usage = ev["usage"]
        if ev.get("type") in {"turn.failed", "error"}:
            error = ev.get("error") or ev.get("message")
            errors.append(f"{ev['type']}: {error or 'Codex reported a fatal turn failure'}")

    return session_id, observed_model, usage, messages, "\n".join(errors)


class CodexAdapter:
    name = "codex"

    def health_check(self) -> AdapterHealth:
        ver_argv, bin_path = resolve_cli_command("codex", ["--version"])
        if not ver_argv:
            return AdapterHealth(name=self.name, installed=False, auth_detail="codex binary not found in PATH")

        ver_res = run_cli_subprocess(argv=ver_argv, cwd=Path.cwd(), timeout_sec=15)
        version = ver_res.stdout.strip().splitlines()[0] if ver_res.stdout.strip() else None

        auth_argv, _ = resolve_cli_command("codex", ["login", "status"])
        auth_res = run_cli_subprocess(argv=auth_argv, cwd=Path.cwd(), timeout_sec=15)
        combined = f"{auth_res.stdout}\n{auth_res.stderr}".strip()
        authenticated = auth_res.returncode == 0 and "logged in" in combined.lower()

        return AdapterHealth(
            name=self.name,
            installed=True,
            binary_path=bin_path,
            version=version,
            authenticated=authenticated,
            auth_detail=combined.splitlines()[0] if combined else "",
        )

    def run_turn(
        self,
        *,
        prompt: str,
        cwd: Path,
        sandbox: str = "read-only",
        session_id: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        logs_dir: Path,
        run_id: str,
        timeout_sec: int = 300,
        extra_env: dict[str, str] | None = None,
    ) -> TurnResult:
        """Run or resume a persistent Codex session (read-only or workspace-write)."""
        # Never embed inner double-quotes in -c flags because Windows cmd.exe /c mangles outer quoting.
        if session_id:
            args = [
                "exec",
                "resume",
                "--json",
                "--skip-git-repo-check",
                "-c",
                f"sandbox_mode={sandbox}",
            ]
            if effort:
                args.extend(["-c", f"model_reasoning_effort={effort}"])
            if model:
                args.extend(["-m", model])
            args.extend([session_id, "-"])
        else:
            args = [
                "exec",
                "--json",
                "-s",
                sandbox,
                "--skip-git-repo-check",
                "-C",
                str(cwd),
            ]
            if effort:
                args.extend(["-c", f"model_reasoning_effort={effort}"])
            if model:
                args.extend(["-m", model])
            args.append("-")

        argv, _ = resolve_cli_command("codex", args)
        if not argv:
            return TurnResult(
                adapter_name=self.name,
                ok=False,
                raw_error="codex binary not found",
            )

        res = run_cli_subprocess(
            argv=argv,
            cwd=cwd,
            stdin_text=prompt,
            timeout_sec=timeout_sec,
            logs_dir=logs_dir,
            run_id=run_id,
            extra_env=extra_env,
        )
        parsed_sid, observed_model, usage, messages, diagnostic = _parse_codex_jsonl(res.stdout)
        effective_sid = parsed_sid or session_id
        effective_model = observed_model or model

        limit = None if res.timed_out else host_limit_error(
            self.name, messages[-1] if messages else "",
            stderr=res.stderr, returncode=res.returncode, diagnostic=diagnostic,
            response_fallback=res.stdout if not messages else "",
        )
        if res.returncode != 0 or limit or diagnostic:
            return TurnResult(
                adapter_name=self.name,
                ok=False,
                model=effective_model,
                session_id=effective_sid,
                response_text="\n\n".join(messages).strip(),
                returncode=res.returncode,
                error_code=HOST_LIMIT if limit else None,
                raw_error=limit or (
                    f"codex timed out after {timeout_sec}s" if res.timed_out
                    else diagnostic or f"codex exited {res.returncode}: {(res.stderr or res.stdout)[:500]}"
                ),
                duration_sec=res.duration_sec,
                stdout_log=str(res.stdout_log) if res.stdout_log else None,
                stderr_log=str(res.stderr_log) if res.stderr_log else None,
                usage=usage,
                timed_out=res.timed_out,
            )

        return TurnResult(
            adapter_name=self.name,
            ok=True,
            model=effective_model,
            session_id=effective_sid,
            response_text=messages[-1] if messages else "",
            returncode=res.returncode,
            duration_sec=res.duration_sec,
            stdout_log=str(res.stdout_log) if res.stdout_log else None,
            stderr_log=str(res.stderr_log) if res.stderr_log else None,
            usage=usage,
        )
