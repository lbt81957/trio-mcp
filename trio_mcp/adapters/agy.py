"""Google Antigravity CLI (`agy`) adapter for zero-bias consultation and multi-turn relay."""

from __future__ import annotations

import json
import os
import shutil
from contextlib import ExitStack
from pathlib import Path

from trio_mcp.adapters.base import HOST_LIMIT, AdapterHealth, TurnResult, host_limit_error
from trio_mcp.adapters.process import run_cli_subprocess
from trio_mcp.workspace import temporary_workspace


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


def _prepare_read_only_workspace(path: Path) -> Path:
    # Antigravity discovers parent workspace customizations up to the nearest Git root.
    # A minimal empty Git root isolates that lookup even when TEMP is inside a checkout.
    path.mkdir(parents=True, exist_ok=True)
    git_dir = path / ".git"
    if path.resolve() != path or any(entry != git_dir for entry in path.iterdir()) or git_dir.resolve() != git_dir:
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
        safe_workspace: Path | None = None,
        restricted_tools: bool = False,
        allow_scratch_writes: bool = False,
    ) -> TurnResult:
        """Run or resume an Antigravity CLI turn without entering plan artifact mode."""
        bin_path = _find_agy_binary()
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
        restricted = read_only and restricted_tools
        if read_only:
            args.append("--sandbox")
        if effort:
            args.extend(["--effort", effort])
        if model:
            args.extend(["--model", model])
        if session_id and (not restricted or (safe_workspace is not None and safe_workspace.is_dir())):
            args.extend(["--resume", session_id])

        with ExitStack() as resources:
            launch_cwd = cwd
            if restricted:
                if safe_workspace is None:
                    safe_workspace = resources.enter_context(temporary_workspace("trio-agy-"))
                launch_cwd = _prepare_read_only_workspace(safe_workspace)
                prompt = f"Read files using absolute paths under {cwd.resolve()}.\n\n{prompt}"
            elif read_only:
                prompt += (
                    "\n\nFor web research, prefer search_web and read_url_content. "
                    "If a source is inaccessible, report it in your response and continue with available sources."
                )
                if allow_scratch_writes:
                    settings = {"permissions": {"allow": [f"write_file({launch_cwd.as_posix()})"]}}
                    args.extend(["--settings", json.dumps(settings)])
                    prompt += (
                        "\nKeep any temporary research files and download scripts under the current "
                        f"scratch directory ({launch_cwd.as_posix()})."
                    )
            effective_prompt = prompt
            spill_path = None
            if len(prompt) > 6000 and cwd.is_dir():
                scratch_root = logs_dir.resolve().parent / "scratch_ctx"
                if read_only or ((cwd / ".git").exists() and not cwd.resolve().is_relative_to(scratch_root)):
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
                    resources.callback(spill_path.unlink, missing_ok=True)
                    with spill_file:
                        spill_file.write(prompt)
                effective_prompt = f'Read and follow the full instructions in "{spill_path.resolve()}".'

            if restricted:
                permissions = {
                    "deny": ["write_file(*)", "command(*)", "mcp(*)", "execute_url(*)"],
                    "allow": [f"read_file({cwd.resolve().as_posix()})"],
                }
                if spill_path is not None:
                    permissions["allow"].append(f"read_file({spill_path.resolve().as_posix()})")
                settings = {"agentMode": "", "toolPermission": "request-review", "permissions": permissions}
                args.extend(["--settings", json.dumps(settings), "--disable-slash-commands"])

            res = run_cli_subprocess(
                argv=[bin_path, f"-p={effective_prompt}", *args],
                cwd=launch_cwd,
                timeout_sec=timeout_sec,
                logs_dir=logs_dir,
                run_id=run_id,
                extra_env=extra_env,
                strip_env_prefixes=("GIT_",) if restricted else (),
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
