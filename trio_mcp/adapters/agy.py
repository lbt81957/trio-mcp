"""Google Antigravity CLI (`agy`) adapter for zero-bias consultation and multi-turn relay."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from trio_mcp.adapters.base import HOST_LIMIT, AdapterHealth, TurnResult, host_limit_error
from trio_mcp.adapters.process import run_cli_subprocess


def find_agy_binary() -> str | None:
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


def _prepare_read_only_workspace(path: Path) -> Path:
    # Antigravity discovers parent workspace customizations up to the nearest Git root.
    # A minimal empty Git root isolates that lookup even when TEMP is inside a checkout.
    path.mkdir(parents=True, exist_ok=True)
    git_dir = path / ".git"
    if path.resolve() != path or git_dir.resolve() != git_dir:
        raise RuntimeError(f"Antigravity read-only workspace is not isolated: {path}")
    git_dir.mkdir(exist_ok=True)
    contents = {"HEAD", "objects", "refs"}
    if any(entry.name not in contents or entry.resolve() != entry for entry in git_dir.iterdir()):
        raise RuntimeError(f"Antigravity read-only workspace has unexpected Git state: {path}")
    for directory in ("objects", "refs"):
        (git_dir / directory).mkdir(exist_ok=True)
    head = git_dir / "HEAD"
    if not head.exists():
        head.write_text("ref: refs/heads/main\n", encoding="utf-8")
    elif head.read_text(encoding="utf-8") != "ref: refs/heads/main\n":
        raise RuntimeError(f"Antigravity read-only workspace has an unexpected Git HEAD: {path}")
    return path


class AgyAdapter:
    name = "agy"

    def prepare_cwd(self, *, cwd: Path, logs_dir: Path, conv_id: str) -> Path:
        """Own the persistent read-only scratch directory for this conversation."""
        root = logs_dir.resolve().parent / "scratch_ctx"
        path = root / conv_id
        if path.parent != root or path.resolve() != path:
            raise RuntimeError(f"Antigravity read-only workspace is not isolated: {path}")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def health_check(self) -> AdapterHealth:
        bin_path = find_agy_binary()
        if not bin_path:
            return AdapterHealth(name=self.name, installed=False, auth_detail="agy binary not found")

        ver_res = run_cli_subprocess(argv=[bin_path, "--version"], cwd=Path.cwd(), timeout_sec=15)
        version = ver_res.stdout.strip().splitlines()[0] if ver_res.stdout.strip() else None

        models_res = run_cli_subprocess(argv=[bin_path, "models"], cwd=Path.cwd(), timeout_sec=25)
        models = {
            match.group(0) for match in re.finditer(
                r"\b(?:claude|gemini|gpt)-[\w.-]+", models_res.stdout, re.IGNORECASE,
            )
        }
        authenticated = models_res.returncode == 0 and not models_res.timed_out and bool(models)
        if authenticated:
            auth_detail = f"authenticated ({len(models)} models available)"
        elif models_res.timed_out:
            auth_detail = "agy models timed out"
        else:
            auth_detail = (models_res.stderr.strip() or models_res.stdout.strip() or "No models reported")[:200]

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
        effort: str | None = None,
        logs_dir: Path,
        run_id: str,
        timeout_sec: int = 300,
        extra_env: dict[str, str] | None = None,
    ) -> TurnResult:
        """Run or resume an Antigravity CLI turn without entering plan artifact mode."""
        bin_path = find_agy_binary()
        if not bin_path:
            return TurnResult(
                adapter_name=self.name,
                ok=False,
                raw_error="agy binary not found",
            )

        logs_dir.mkdir(parents=True, exist_ok=True)
        cli_log = logs_dir.resolve() / f"{run_id}.agy.log"
        args = ["--output-format", "stream-json", "--log-file", str(cli_log)]
        read_only = sandbox == "read-only"
        if read_only:
            args.append("--sandbox")
        if effort:
            args.extend(["--effort", effort])
        if model:
            args.extend(["--model", model])
        if session_id:
            args.extend(["--resume", session_id])

        launch_cwd = cwd
        if read_only:
            scratch_root = logs_dir.resolve().parent / "scratch_ctx"
            if cwd.parent != scratch_root:
                cwd = self.prepare_cwd(cwd=cwd, logs_dir=logs_dir, conv_id=run_id)
            launch_cwd = _prepare_read_only_workspace(cwd)
            extra_env = {**(extra_env or {}), **dict.fromkeys(("TMP", "TEMP", "TMPDIR"), str(launch_cwd))}
            settings = {"permissions": {"allow": [f"write_file({launch_cwd.as_posix()})"]}}
            args.extend(["--settings", json.dumps(settings)])
            prompt += (
                "\n\nFor web research, prefer search_web and read_url_content. "
                "If a source is inaccessible, report it in your response and continue with available sources."
                "\nKeep any temporary research files and download scripts under the current "
                f"scratch directory ({launch_cwd.as_posix()})."
            )
        effective_prompt = prompt
        if len(prompt) > 6000:
            # A sandboxed CLI can only read the supplied context inside its own scratch directory.
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=launch_cwd if read_only else logs_dir,
                prefix=f"{run_id}.", suffix=".prompt.txt", delete=False,
            ) as spill:
                spill.write(prompt)
                spill_path = Path(spill.name)
            effective_prompt = f'Read and follow the full instructions in "{spill_path.resolve()}".'

        res = run_cli_subprocess(
            argv=[bin_path, f"-p={effective_prompt}", *args],
            cwd=launch_cwd,
            timeout_sec=timeout_sec,
            logs_dir=logs_dir,
            run_id=run_id,
            extra_env=extra_env,
            strip_env_prefixes=("GIT_",) if read_only else (),
        )

        payload, parsed_sid, messages = _parse_agy_output(res.stdout)
        denied = [
            action["action"] for action in (payload.get("denied_actions") or [])
            if isinstance(action, dict) and isinstance(action.get("action"), str)
        ]
        diagnostics = f"\nagy CLI log: {cli_log}"
        if denied:
            diagnostics = f"\nagy denied_actions: {', '.join(dict.fromkeys(denied))}{diagnostics}"

        final_response = str(payload.get("response") or "").strip()
        status = str(payload.get("status", ""))
        ok = status.upper() == "SUCCESS" or (not status and bool(final_response))
        response_text = final_response
        if ok and final_response and messages:
            response_text = messages[-1].strip() or final_response
        limit = None if res.timed_out else host_limit_error(
            self.name, response_text,
            stderr=res.stderr, returncode=res.returncode, diagnostic=f"{status}\n{payload.get('error') or ''}",
            response_fallback=messages[-1] if messages else res.stdout,
        )
        if not res.timed_out and not limit and final_response != response_text:
            limit = host_limit_error(self.name, final_response)
        if res.returncode != 0 or limit:
            return TurnResult(
                adapter_name=self.name,
                ok=False,
                model=model,
                session_id=parsed_sid or session_id,
                response_text=response_text if limit else "\n\n".join(messages).strip() or final_response,
                returncode=res.returncode,
                error_code=HOST_LIMIT if limit else None,
                raw_error=(limit or (
                    f"agy timed out after {timeout_sec}s" if res.timed_out
                    else f"agy exited {res.returncode}: {(res.stderr or res.stdout)[:500]}"
                )) + diagnostics,
                duration_sec=res.duration_sec,
                stdout_log=str(res.stdout_log) if res.stdout_log else None,
                stderr_log=str(res.stderr_log) if res.stderr_log else None,
                cli_log=str(cli_log),
                denied_actions=denied,
                timed_out=res.timed_out,
            )

        if not payload:
            return TurnResult(
                adapter_name=self.name,
                ok=False,
                model=model,
                session_id=parsed_sid or session_id,
                response_text="\n\n".join(messages).strip(),
                raw_error=f"Failed to parse agy JSON output: expected a response object{diagnostics}",
                returncode=res.returncode,
                duration_sec=res.duration_sec,
                stdout_log=str(res.stdout_log) if res.stdout_log else None,
                stderr_log=str(res.stderr_log) if res.stderr_log else None,
                cli_log=str(cli_log),
            )

        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}

        return TurnResult(
            adapter_name=self.name,
            ok=ok,
            model=model,
            session_id=parsed_sid or session_id,
            response_text=response_text,
            raw_error=None if ok else f"{payload.get('error') or f'agy status={status}'}{diagnostics}",
            returncode=res.returncode,
            duration_sec=res.duration_sec,
            stdout_log=str(res.stdout_log) if res.stdout_log else None,
            stderr_log=str(res.stderr_log) if res.stderr_log else None,
            cli_log=str(cli_log),
            denied_actions=denied,
            usage=usage,
        )
