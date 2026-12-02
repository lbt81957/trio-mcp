"""Google Antigravity CLI (`agy`) adapter for zero-bias consultation and multi-turn relay."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from trio_mcp.adapters.base import AdapterHealth, TurnResult
from trio_mcp.adapters.process import run_cli_subprocess


def _find_agy_binary() -> str | None:
    found = shutil.which("agy") or shutil.which("agy.exe")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidate = Path(local_app) / "agy" / "bin" / "agy.exe"
        if candidate.exists():
            return str(candidate)
    return None


def _parse_agy_output(stdout: str) -> tuple[dict, str | None, list[str]]:
    result, session_id = {}, None
    messages: dict[int, list[str]] = {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        session_id = event.get("conversation_id") or session_id
        if event.get("event") == "result":
            result = event["result"]
        elif event.get("event") == "step_update":
            step = event["step_update"]
            session_id = step.get("conversation_id") or session_id
            if step.get("step_type") == "agent_response" and step.get("text_delta"):
                messages.setdefault(step["step_index"], []).append(step["text_delta"])
        elif "response" in event:
            result = event
    return result, result.get("conversation_id") or session_id, ["".join(parts) for parts in messages.values()]


class AgyAdapter:
    name = "agy"

    def health_check(self) -> AdapterHealth:
        bin_path = _find_agy_binary()
        if not bin_path:
            return AdapterHealth(name=self.name, installed=False, auth_detail="agy binary not found")

        ver_res = run_cli_subprocess(argv=[bin_path, "--version"], cwd=Path.cwd(), timeout_sec=15)
        version = ver_res.stdout.strip().splitlines()[0] if ver_res.stdout.strip() else None

        models_res = run_cli_subprocess(argv=[bin_path, "models"], cwd=Path.cwd(), timeout_sec=25)
        authenticated = models_res.returncode == 0 and "gemini" in models_res.stdout.lower()
        model_count = len([line for line in models_res.stdout.splitlines() if "\t" in line])
        auth_detail = (
            f"authenticated ({model_count} models available)"
            if authenticated
            else (models_res.stderr or models_res.stdout).strip()[:200]
        )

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
        effort: str | None = "medium",
        logs_dir: Path,
        run_id: str,
        timeout_sec: int = 300,
        extra_env: dict[str, str] | None = None,
    ) -> TurnResult:
        """Run or resume an Antigravity CLI turn without entering plan artifact mode."""
        bin_path = _find_agy_binary()
        if not bin_path:
            return TurnResult(
                adapter_name=self.name,
                ok=False,
                raw_error="agy binary not found",
            )

        args = ["--output-format", "stream-json"]
        if sandbox == "read-only":
            args.append("--sandbox")
        if effort:
            args.extend(["--effort", effort])
        if model:
            args.extend(["--model", model])
        if session_id:
            args.extend(["--resume", session_id])

        local_spill = None
        try:
            effective_prompt = prompt
            if len(prompt) > 6000 and cwd.is_dir():
                scratch_root = logs_dir.resolve().parent / "scratch_ctx"
                if (cwd / ".git").exists() and not cwd.resolve().is_relative_to(scratch_root):
                    logs_dir.mkdir(parents=True, exist_ok=True)
                    spill_path = logs_dir / f"{run_id}.prompt.txt"
                    spill_path.write_text(prompt, encoding="utf-8")
                else:
                    spill_path = cwd / ".trio_prompt.txt"
                    try:
                        spill_file = spill_path.open("x", encoding="utf-8")
                    except FileExistsError:
                        spill_path = cwd / f".trio_prompt_{run_id}.txt"
                        spill_file = spill_path.open("x", encoding="utf-8")
                    local_spill = spill_path
                    with spill_file:
                        spill_file.write(prompt)
                effective_prompt = f'Read and follow the full instructions in "{spill_path.resolve()}".'

            res = run_cli_subprocess(
                argv=[bin_path, f"-p={effective_prompt}", *args],
                cwd=cwd,
                timeout_sec=timeout_sec,
                logs_dir=logs_dir,
                run_id=run_id,
                extra_env=extra_env,
            )
        finally:
            if local_spill is not None:
                local_spill.unlink(missing_ok=True)

        payload, parsed_sid, messages = _parse_agy_output(res.stdout)

        if res.returncode != 0:
            return TurnResult(
                adapter_name=self.name,
                ok=False,
                model=model,
                session_id=parsed_sid or session_id,
                response_text="\n\n".join(messages).strip() or str(payload.get("response", "")).strip(),
                raw_error=(
                    f"agy timed out after {timeout_sec}s" if res.timed_out
                    else f"agy exited {res.returncode}: {(res.stderr or res.stdout)[:500]}"
                ),
                duration_sec=res.duration_sec,
                stdout_log=str(res.stdout_log) if res.stdout_log else None,
                stderr_log=str(res.stderr_log) if res.stderr_log else None,
                timed_out=res.timed_out,
            )

        if not payload:
            return TurnResult(
                adapter_name=self.name,
                ok=False,
                model=model,
                session_id=parsed_sid or session_id,
                response_text="\n\n".join(messages).strip(),
                raw_error="Failed to parse agy JSON output: expected a response object",
                duration_sec=res.duration_sec,
                stdout_log=str(res.stdout_log) if res.stdout_log else None,
                stderr_log=str(res.stderr_log) if res.stderr_log else None,
            )

        final_response = str(payload.get("response", "")).strip()
        status = str(payload.get("status", ""))
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        ok = status.upper() == "SUCCESS" or (not status and bool(final_response))
        response_text = messages[-1].strip() if ok and final_response and messages else final_response

        return TurnResult(
            adapter_name=self.name,
            ok=ok,
            model=model,
            session_id=parsed_sid or session_id,
            response_text=response_text,
            raw_error=None if ok else (payload.get("error") or f"agy status={status}"),
            duration_sec=res.duration_sec,
            stdout_log=str(res.stdout_log) if res.stdout_log else None,
            stderr_log=str(res.stderr_log) if res.stderr_log else None,
            usage=usage,
        )
