"""Claude Code CLI adapter (read-only consultation and session resume)."""

from __future__ import annotations

import json
from pathlib import Path

from trio_mcp.adapters.base import AdapterHealth, TurnResult
from trio_mcp.adapters.process import resolve_cli_command, run_cli_subprocess


def _parse_claude_output(stdout: str) -> tuple[dict, str | None, list[str]]:
    result, session_id, messages, partial = {}, None, [], []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        session_id = event.get("session_id") or session_id
        if event.get("type") == "result" or "result" in event:
            result = event
        elif event.get("type") == "assistant":
            content = (event.get("message") or {}).get("content", [])
            text = "\n".join(block["text"] for block in content if block.get("type") == "text")
            if text:
                messages.append(text)
                partial.clear()
        elif event.get("type") == "stream_event":
            delta = (event.get("event") or {}).get("delta") or {}
            if delta.get("type") == "text_delta":
                partial.append(delta["text"])
    if partial:
        messages.append("".join(partial))
    return result, session_id, messages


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
        extra_env: dict[str, str] | None = None,
        restricted_tools: bool = False,
    ) -> TurnResult:
        """Run or resume a persistent Claude Code session."""
        args = ["-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        if sandbox == "read-only":
            args.extend([
                "--permission-mode", "dontAsk", "--tools", "Read,Grep,Glob", "--allowedTools", "Read,Grep,Glob",
            ])
            if restricted_tools:
                args.extend([
                    "--safe-mode", "--setting-sources", "user", "--settings", json.dumps({"disableAllHooks": True}),
                    "--strict-mcp-config", "--disallowedTools", "mcp__*",
                ])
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
            extra_env=extra_env,
        )

        outer, parsed_sid, messages = _parse_claude_output(res.stdout)
        result_text = str(outer.get("result", "")).strip()
        if res.returncode != 0:
            return TurnResult(
                adapter_name=self.name,
                ok=False,
                model=model,
                session_id=parsed_sid or session_id,
                response_text=result_text or "\n\n".join(messages).strip(),
                raw_error=(
                    f"claude timed out after {timeout_sec}s" if res.timed_out
                    else f"claude exited {res.returncode}: {(res.stderr or res.stdout)[:500]}"
                ),
                duration_sec=res.duration_sec,
                stdout_log=str(res.stdout_log) if res.stdout_log else None,
                stderr_log=str(res.stderr_log) if res.stderr_log else None,
                timed_out=res.timed_out,
            )

        if not outer:
            return TurnResult(
                adapter_name=self.name,
                ok=False,
                model=model,
                session_id=parsed_sid or session_id,
                response_text="\n\n".join(messages).strip(),
                raw_error="Failed to parse claude JSON output: no result event",
                duration_sec=res.duration_sec,
                stdout_log=str(res.stdout_log) if res.stdout_log else None,
                stderr_log=str(res.stderr_log) if res.stderr_log else None,
            )

        model_usage = outer.get("modelUsage") or {}
        observed_model = next(iter(model_usage.keys()), None) or model
        is_error = bool(outer.get("is_error"))
        return TurnResult(
            adapter_name=self.name,
            ok=not is_error,
            model=observed_model,
            session_id=parsed_sid or session_id,
            response_text=result_text,
            raw_error=(result_text[:500] if is_error else None),
            duration_sec=res.duration_sec,
            stdout_log=str(res.stdout_log) if res.stdout_log else None,
            stderr_log=str(res.stderr_log) if res.stderr_log else None,
            usage=model_usage,
        )
