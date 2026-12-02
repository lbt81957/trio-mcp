"""Core three-harness relay: lossless ask/reply, sandboxed worktree dispatch, and calibrated review."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from trio_mcp.adapters import AgyAdapter, ClaudeAdapter, CodexAdapter, TurnResult
from trio_mcp.config import load_roles, repo_allows_unsandboxed_write, resolve_target
from trio_mcp.store import IN_PROGRESS, ConversationRecord, TrioStore, utc_now_iso


logger = logging.getLogger(__name__)
REVIEW_INSTRUCTION = "End your FINAL message with a first line of exactly PASS or REVISE."


class RelayOutcome(BaseModel):
    conversation: ConversationRecord
    turn: TurnResult | None = None
    diff_stat: str = ""
    diff_excerpt: str = ""
    verdict: str | None = None
    revise_count: int = 0
    escalation_advisory: str | None = None


def apply_turn_result(conv: ConversationRecord, turn: TurnResult) -> None:
    conv.remote_session_id = turn.session_id or conv.remote_session_id
    conv.status = "timeout" if turn.timed_out else "done" if turn.ok else "failed"
    conv.last_summary = (turn.response_text or turn.raw_error or "")[:300]
    conv.last_response = turn.response_text
    conv.error = turn.raw_error
    conv.updated_at = utc_now_iso()


def get_adapter(name: str):
    mapping = {
        "agy": AgyAdapter(),
        "codex": CodexAdapter(),
        "claude": ClaudeAdapter(),
    }
    key = name.strip().lower()
    if key not in mapping:
        raise ValueError(f"Unsupported harness '{name}'. Supported: {', '.join(mapping)}")
    return mapping[key]


def _git(work_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(work_dir), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("Git executable not found. Install Git and add it to PATH.") from exc
    if check and result.returncode != 0:
        raise RuntimeError(f"Git {args[0]} failed in {work_dir}: {result.stderr.strip()}")
    return result


def capture_git_diff(work_dir: Path, base_ref: str = "HEAD") -> tuple[str, str]:
    """Capture committed and uncommitted changes relative to base_ref, plus untracked text."""
    status = _git(work_dir, "status", "--porcelain", "--untracked-files=all").stdout
    if base_ref == "HEAD" and _git(work_dir, "rev-parse", "--verify", "HEAD", check=False).returncode:
        # An unborn branch has no HEAD. Compare against Git's empty tree.
        base_ref = _git(work_dir, "hash-object", "-t", "tree", os.devnull).stdout.strip()
    stat = _git(work_dir, "diff", "--stat", base_ref, "--").stdout
    diff_parts = [_git(work_dir, "diff", "--no-color", base_ref, "--").stdout]
    if any(line.startswith("?? ") for line in status.splitlines()):
        untracked = _git(work_dir, "ls-files", "--others", "--exclude-standard", "-z").stdout
        for rel in untracked.rstrip("\0").split("\0"):
            target = work_dir / rel
            if not target.is_symlink() and target.is_file():
                with target.open(encoding="utf-8", errors="replace") as file:
                    preview = file.read(2500)
                diff_parts.append(f"\n--- /dev/null\n+++ b/{rel}\n{preview}\n")
    diff_text = "".join(diff_parts)
    if len(diff_text) > 16000:
        notice = f"\n[TRUNCATED diff from {len(diff_text)} characters]"
        diff_text = diff_text[:16000 - len(notice)] + notice
    return "\n".join(part for part in (status.rstrip(), stat.strip()) if part), diff_text


def _create_isolated_worktree(store: TrioStore, conv_id: str) -> tuple[Path, str, str]:
    worktree_dir = (store.worktrees_dir / conv_id).resolve()
    branch_name = f"trio/{conv_id}"
    base_sha = _git(store.repo_root, "rev-parse", "HEAD").stdout.strip()
    _git(store.repo_root, "worktree", "add", "-b", branch_name, str(worktree_dir), base_sha)
    return worktree_dir, branch_name, base_sha


def _job_stem(conv: ConversationRecord, run_id: str) -> str:
    return conv.conv_id if run_id == f"dispatch_{conv.conv_id}" else run_id


def _role_timeout(store: TrioStore, conv: ConversationRecord) -> int:
    role = conv.role or {"ask": "strategist", "dispatch": "coder", "review": "reviewer"}[conv.mode]
    roles = load_roles(store.repo_root)
    return roles[role].timeout_sec if role in roles else 1800


def _worker_temp_env(store: TrioStore, conv_id: str) -> dict[str, str]:
    path = store.tmp_dir / conv_id
    path.mkdir(parents=True, exist_ok=True)
    return dict.fromkeys(("TMP", "TEMP", "TMPDIR"), str(path))


def _remove_worker_temp(store: TrioStore, conv_id: str) -> None:
    path = store.tmp_dir / conv_id
    try:
        resolved_root = store.tmp_dir.resolve()
        resolved_path = path.resolve()
        if resolved_root != store.tmp_dir or resolved_path != path or resolved_path.parent != resolved_root:
            raise OSError(f"Temporary directory resolves outside its expected location: {resolved_path}")
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except (OSError, RuntimeError) as exc:
        logger.warning("Could not remove worker temporary directory %s: %s", path, exc)


def _execute_turn(
    store: TrioStore,
    conv: ConversationRecord,
    prompt: str,
    *,
    run_id: str,
    sandbox: str,
    mode: str,
    session_id: str | None = None,
    adapter_override: Any | None = None,
    worker: bool = False,
) -> TurnResult:
    cwd = Path(conv.cwd)
    if not cwd.is_dir():
        raise RuntimeError(f"Working directory for {conv.conv_id} no longer exists: {cwd}")
    context_file = store.trio_dir / "context.md"
    if context_file.is_file():
        prompt = f"Repository context (auto-included)\n\n{context_file.read_text(encoding='utf-8')}\n\n{prompt}"
    if conv.mode == "review" or conv.role == "reviewer":
        prompt = f"{prompt}\n\n{REVIEW_INSTRUCTION}"
    adapter = adapter_override or get_adapter(conv.harness)
    use_worker_temp = worker or conv.mode == "dispatch"
    extra_env = {}
    try:
        if use_worker_temp:
            extra_env = {"extra_env": _worker_temp_env(store, conv.conv_id)}
        turn = adapter.run_turn(
            prompt=prompt,
            cwd=cwd,
            sandbox=sandbox,
            session_id=session_id,
            model=conv.model,
            effort=conv.effort,
            logs_dir=store.logs_dir,
            run_id=run_id,
            timeout_sec=conv.timeout_sec if conv.timeout_sec is not None else _role_timeout(store, conv),
            **extra_env,
        )
    finally:
        if use_worker_temp and not worker:
            _remove_worker_temp(store, conv.conv_id)

    conv.harness = adapter.name
    if conv.mode == "review":
        apply_review_result(store, conv, turn, conv.review_key or f"{cwd}:HEAD")
    else:
        apply_turn_result(conv, turn)
    if mode == "reply":
        conv.turn_count += 1
    if conv.mode == "dispatch" and conv.worktree_path:
        try:
            conv.diff_stat, conv.diff_excerpt = capture_git_diff(cwd, conv.base_sha or "HEAD")
        except (OSError, RuntimeError) as exc:
            logger.warning("Could not capture worktree diff for %s: %s", conv.conv_id, exc)
    return turn


def _run_conversation(
    store: TrioStore,
    conv: ConversationRecord,
    prompt: str,
    *,
    background: bool,
    run_id: str,
    sandbox: str,
    mode: str,
    session_id: str | None = None,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    if background:
        return _launch_background_job(
            store, conv, prompt, run_id=run_id, sandbox=sandbox, mode=mode, session_id=session_id,
        )
    conv.status = "running"
    conv.pid = None
    conv.run_id = run_id
    store.save_conversation(conv, start_reply=mode == "reply")
    try:
        turn = _execute_turn(
            store, conv, prompt, run_id=run_id, sandbox=sandbox, mode=mode,
            session_id=session_id, adapter_override=adapter_override,
        )
    except Exception as exc:
        turn = TurnResult(adapter_name=conv.harness, ok=False, raw_error=str(exc))
        apply_turn_result(conv, turn)
        if conv.mode == "review":
            conv.verdict = "UNKNOWN"
    try:
        store.write_response(conv)
    except OSError:
        logger.exception("Could not write response file for %s", conv.conv_id)
    store.save_conversation(conv)
    return RelayOutcome(
        conversation=conv, turn=turn, diff_stat=conv.diff_stat, diff_excerpt=conv.diff_excerpt,
        verdict=conv.verdict, revise_count=conv.revise_count, escalation_advisory=conv.escalation_advisory,
    )


def write_job_file(path: Path, payload: dict) -> None:
    pending = path.with_suffix(".json.tmp")
    try:
        pending.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def finish_background_job(store: TrioStore, conv: ConversationRecord, job_file: Path, payload: dict) -> None:
    payload.update(status=conv.status, finished_at=conv.updated_at)
    try:
        write_job_file(job_file, payload)
    except OSError:
        logger.exception("Could not update job metadata for %s", conv.conv_id)
    error = " ".join((conv.error or conv.status).splitlines())
    terminal = f"DONE {conv.updated_at}" if conv.status == "done" else f"FAILED {conv.updated_at} {error}"
    stem = job_file.name.removesuffix(".job.json")
    try:
        with (store.logs_dir / f"{stem}.worker.log").open("a", encoding="utf-8") as log_file:
            log_file.write(terminal + "\n")
    except OSError:
        logger.exception("Could not write terminal worker log for %s", conv.conv_id)


def _launch_background_job(
    store: TrioStore,
    conv: ConversationRecord,
    prompt: str,
    *,
    run_id: str,
    sandbox: str,
    mode: str,
    session_id: str | None = None,
) -> RelayOutcome:
    conv_id = conv.conv_id
    job_stem = _job_stem(conv, run_id)
    job_file = store.logs_dir / f"{job_stem}.job.json"
    job_payload = {
        "harness": conv.harness,
        "prompt": prompt,
        "cwd": conv.cwd,
        "model": conv.model,
        "effort": conv.effort,
        "timeout_sec": conv.timeout_sec,
        "run_id": run_id,
        "sandbox": sandbox,
        "mode": mode,
        "session_id": session_id,
        "review_key": conv.review_key,
        "status": "queued",
    }
    conv.status = "queued"
    conv.pid = None
    conv.run_id = run_id
    conv.error = None
    conv.last_summary = f"Queued in background ({conv.harness}, effort={conv.effort})..."
    conv.updated_at = utc_now_iso()
    store.save_conversation(conv, start_reply=mode == "reply")

    env = os.environ.copy()
    # Run the same checkout as the launcher, including when invoked from a worktree.
    source_root = str(Path(__file__).resolve().parents[1])
    python_path = env.get("PYTHONPATH")
    env["PYTHONPATH"] = os.pathsep.join((source_root, python_path)) if python_path else source_root
    popen_kwargs: dict[str, Any] = {
        "cwd": str(store.repo_root),
        "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        popen_kwargs["start_new_session"] = True

    try:
        write_job_file(job_file, job_payload)
        env.update(_worker_temp_env(store, conv_id))
        with (store.logs_dir / f"{job_stem}.worker.log").open("wb") as log_file:
            log_file.write((conv.last_summary + "\n").encode("utf-8"))
            log_file.flush()
            proc = subprocess.Popen(
                [sys.executable, "-P", "-m", "trio_mcp.worker", str(store.repo_root), conv_id, str(job_file)],
                stdout=log_file,
                stderr=subprocess.STDOUT,
                **popen_kwargs,
            )
    except OSError as exc:
        _remove_worker_temp(store, conv_id)
        if store.fail_running_worker(conv_id, None, f"Could not launch background worker: {exc}"):
            failed = store.get_conversation(conv_id)
            finish_background_job(store, failed, job_file, job_payload)
            store.write_response(failed)
    else:
        store.set_worker_pid(conv_id, run_id, proc.pid)
    return RelayOutcome(conversation=store.get_conversation(conv_id))


def ask_peer(
    store: TrioStore,
    *,
    prompt: str,
    to: str | None = None,
    role: str | None = "strategist",
    effort: str | None = None,
    model: str | None = None,
    clean_context: bool | None = None,
    timeout_sec: int | None = None,
    background: bool = False,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Consult another AI harness read-only (default: strategist -> agy with zero codebase context)."""
    harness_name, norm_role, cfg = resolve_target(to, role, store.repo_root)
    use_clean = cfg.clean_context if clean_context is None else clean_context
    eff_effort = effort if effort is not None else (cfg.effort or "high")
    eff_model = model if model is not None else cfg.model
    eff_timeout = timeout_sec if timeout_sec is not None else cfg.timeout_sec

    conv_id = f"conv_{uuid.uuid4().hex[:8]}"
    run_id = f"ask_{conv_id}"

    store.init_workspace()
    target_cwd = store.repo_root
    if use_clean:
        target_cwd = (store.scratch_ctx_dir / conv_id).resolve()
        target_cwd.mkdir(parents=True, exist_ok=True)

    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=conv_id,
        harness=harness_name,
        role=norm_role,
        mode="ask",
        cwd=str(target_cwd),
        effort=eff_effort,
        model=eff_model,
        timeout_sec=eff_timeout,
        clean_context=use_clean,
        run_id=run_id,
        original_prompt=prompt,
        created_at=now,
        updated_at=now,
    )
    return _run_conversation(
        store, conv, prompt, background=background, run_id=run_id,
        sandbox="read-only", mode="ask", adapter_override=adapter_override,
    )


def _check_write_dispatch(store: TrioStore, harness: str, allowed: bool) -> None:
    if os.name == "nt" and harness != "codex" and not allowed and not repo_allows_unsandboxed_write(store.repo_root, harness):
        raise PermissionError(
            f"Write dispatch to '{harness}' on native Windows lacks an OS write sandbox. "
            "Use Codex, pass allow_unsandboxed_write=True explicitly, or opt in for this harness in .trio/roles.toml."
        )


def dispatch_peer(
    store: TrioStore,
    *,
    prompt: str,
    to: str | None = None,
    role: str | None = "coder",
    use_worktree: bool | None = None,
    effort: str | None = None,
    model: str | None = None,
    timeout_sec: int | None = None,
    background: bool = False,
    allow_unsandboxed_write: bool = False,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Dispatch a coding task into an isolated git worktree (sync or detached background job)."""
    harness_name, norm_role, cfg = resolve_target(to, role, store.repo_root)
    _check_write_dispatch(store, harness_name, allow_unsandboxed_write)

    eff_worktree = True if use_worktree is None else use_worktree
    eff_effort = effort if effort is not None else (cfg.effort or "xhigh")
    eff_model = model if model is not None else cfg.model
    eff_timeout = timeout_sec if timeout_sec is not None else cfg.timeout_sec

    conv_id = f"wrk_{uuid.uuid4().hex[:8]}"
    run_id = f"dispatch_{conv_id}"

    store.init_workspace()
    worktree_path: Path | None = None
    branch_name: str | None = None
    base_sha: str | None = None
    target_cwd = store.repo_root
    if eff_worktree:
        worktree_path, branch_name, base_sha = _create_isolated_worktree(store, conv_id)
        target_cwd = worktree_path

    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=conv_id,
        harness=harness_name,
        role=norm_role,
        mode="dispatch",
        cwd=str(target_cwd),
        worktree_path=str(worktree_path) if worktree_path else None,
        branch_name=branch_name,
        base_sha=base_sha,
        effort=eff_effort,
        model=eff_model,
        timeout_sec=eff_timeout,
        run_id=run_id,
        original_prompt=prompt,
        allow_unsandboxed_write=allow_unsandboxed_write,
        created_at=now,
        updated_at=now,
    )
    return _run_conversation(
        store, conv, prompt, background=background, run_id=run_id,
        sandbox="workspace-write", mode="dispatch", adapter_override=adapter_override,
    )


def retry_peer(
    store: TrioStore,
    *,
    conv_id: str,
    timeout_sec: int | None = None,
    background: bool = True,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Replay the first prompt in a new session in the original working directory."""
    original = refresh_worker_status(store, store.get_conversation(conv_id))
    if original.status not in {"failed", "timeout"}:
        raise ValueError(f"Conversation {conv_id} must be failed or timed out to retry.")
    if original.cleaned or not Path(original.cwd).is_dir():
        raise RuntimeError(f"Working directory for {conv_id} no longer exists or has been cleaned up: {original.cwd}")
    if original.mode == "dispatch":
        _check_write_dispatch(store, original.harness, original.allow_unsandboxed_write)

    prompt, review_key = original.original_prompt, original.review_key
    if prompt is None:
        # Older detached runs kept the original prompt only in the job payload.
        original_run = f"{original.mode}_{conv_id}"
        job_file = store.logs_dir / f"{_job_stem(original, original_run)}.job.json"
        try:
            payload = json.loads(job_file.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                prompt, review_key = payload.get("prompt"), payload.get("review_key")
        except (OSError, ValueError):
            pass
    if not isinstance(prompt, str):
        raise ValueError(f"Conversation {conv_id} has no saved original prompt. Submit it again as a new request.")

    prefix = {"ask": "conv", "dispatch": "wrk", "review": "rev"}[original.mode]
    new_id = f"{prefix}_{uuid.uuid4().hex[:8]}"
    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=new_id, harness=original.harness, role=original.role, mode=original.mode,
        cwd=original.cwd, worktree_path=original.worktree_path, branch_name=original.branch_name,
        clean_context=original.clean_context, base_sha=original.base_sha, effort=original.effort,
        model=original.model, timeout_sec=timeout_sec if timeout_sec is not None else original.timeout_sec,
        diff_stat=original.diff_stat if original.mode == "review" else "",
        diff_excerpt=original.diff_excerpt if original.mode == "review" else "",
        original_prompt=prompt, review_key=review_key, retry_of=conv_id,
        allow_unsandboxed_write=original.allow_unsandboxed_write, created_at=now, updated_at=now,
    )
    if conv.timeout_sec is None:
        conv.timeout_sec = _role_timeout(store, conv)
    return _run_conversation(
        store, conv, prompt, background=background, run_id=f"{conv.mode}_{new_id}",
        sandbox="workspace-write" if conv.mode == "dispatch" else "read-only",
        mode=conv.mode, adapter_override=adapter_override,
    )


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: PID is gone
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0: process exited
        finally:
            kernel.CloseHandle(handle)

    try:
        # Reap exited children of a long-lived MCP server before probing their PIDs.
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def refresh_worker_status(store: TrioStore, conv: ConversationRecord) -> ConversationRecord:
    if conv.status in IN_PROGRESS and conv.pid is not None and not is_pid_alive(conv.pid):
        changed = store.fail_running_worker(conv.conv_id, conv.pid, "Worker process exited unexpectedly (orphaned)")
        conv = store.get_conversation(conv.conv_id)
        if changed and conv.run_id:
            job_file = store.logs_dir / f"{_job_stem(conv, conv.run_id)}.job.json"
            try:
                payload = json.loads(job_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                payload = {}
            _remove_worker_temp(store, conv.conv_id)
            finish_background_job(store, conv, job_file, payload if isinstance(payload, dict) else {})
    return conv


def wait_for_conversation(store: TrioStore, conv_id: str, wait_sec: int) -> ConversationRecord:
    deadline = time.monotonic() + min(max(wait_sec, 0), 600)
    while True:
        conv = refresh_worker_status(store, store.get_conversation(conv_id))
        remaining = deadline - time.monotonic()
        if conv.status not in IN_PROGRESS or remaining <= 0:
            return conv
        time.sleep(min(1, remaining))


def read_log_tail(store: TrioStore, conv: ConversationRecord, tail_lines: int) -> str:
    if tail_lines <= 0:
        return ""

    run_ids = [conv.run_id] if conv.run_id else [f"{conv.mode}_{conv.conv_id}"]
    if not conv.run_id and conv.turn_count > 1:
        run_ids.append(f"reply_{conv.conv_id}_t{conv.turn_count}")
    paths = [
        store.logs_dir / f"{run_id}.{kind}.log"
        for run_id in run_ids
        for kind in ("stdout", "stderr", "worker")
    ]
    if not conv.run_id or conv.run_id == f"dispatch_{conv.conv_id}":
        paths.append(store.logs_dir / f"{conv.conv_id}.worker.log")

    latest = None
    latest_mtime = -1
    for path in paths:
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        if stat.st_size and stat.st_mtime_ns > latest_mtime:
            latest = path
            latest_mtime = stat.st_mtime_ns
    if latest is None:
        return ""
    try:
        with latest.open(encoding="utf-8", errors="replace") as log_file:
            return "".join(deque(log_file, maxlen=tail_lines))
    except FileNotFoundError:
        return ""


def reply_peer(
    store: TrioStore,
    *,
    conv_id: str,
    message: str,
    effort: str | None = None,
    model: str | None = None,
    timeout_sec: int | None = None,
    background: bool = False,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Continue a lossless multi-turn ask or dispatch conversation."""
    conv = refresh_worker_status(store, store.get_conversation(conv_id))
    cwd = Path(conv.cwd)
    if not cwd.is_dir():
        raise RuntimeError(f"Working directory for {conv_id} no longer exists: {cwd}")
    if conv.status in IN_PROGRESS:
        raise RuntimeError(f"Conversation {conv_id} is still running in the background; check status first.")
    if not conv.remote_session_id:
        raise RuntimeError(f"Conversation {conv_id} has no remote_session_id to resume.")
    if not conv.resumable:
        raise RuntimeError(f"Conversation {conv_id} is no longer resumable.")

    sandbox = "workspace-write" if conv.mode == "dispatch" else "read-only"
    eff_effort = effort if effort is not None else conv.effort
    if eff_effort is None:
        eff_effort = "medium" if conv.mode == "ask" else "high"
    eff_model = model if model is not None else conv.model
    eff_timeout = timeout_sec if timeout_sec is not None else conv.timeout_sec
    if eff_timeout is None:
        eff_timeout = _role_timeout(store, conv)
    run_id = f"reply_{conv_id}_t{conv.turn_count + 1}"

    conv.effort = eff_effort
    conv.model = eff_model
    conv.timeout_sec = eff_timeout
    return _run_conversation(
        store, conv, message, background=background, run_id=run_id, sandbox=sandbox,
        mode="reply", session_id=conv.remote_session_id, adapter_override=adapter_override,
    )


def _parse_review_verdict(text: str) -> str:
    lines = text.splitlines()
    first = next((line for line in lines if line.strip()), "")
    match = re.match(r"^\s*\**(PASS|REVISE)\**\b", first)
    if match:
        return match.group(1)
    for line in lines:
        match = re.fullmatch(r"\s*Verdict:\s*\**(PASS|REVISE)\**\s*", line)
        if match:
            return match.group(1)
    return "UNKNOWN"


def apply_review_result(store: TrioStore, conv: ConversationRecord, turn: TurnResult, review_key: str) -> None:
    apply_turn_result(conv, turn)
    verdict = _parse_review_verdict(turn.response_text) if turn.ok and not turn.timed_out else "UNKNOWN"
    conv.verdict = verdict
    conv.revise_count = (
        store.record_review_outcome(review_key, verdict) if verdict != "UNKNOWN" else store.get_revise_count(review_key)
    )
    conv.last_summary = f"{verdict}: {conv.last_summary[:260]}"
    conv.escalation_advisory = None
    if verdict == "REVISE" and conv.revise_count >= 2:
        conv.escalation_advisory = (
            f"This review target has received {conv.revise_count} consecutive REVISE verdicts. "
            "Escalate to human judgment instead of looping automatically."
        )


def review_diff(
    store: TrioStore,
    *,
    to: str | None = None,
    role: str | None = "reviewer",
    target_conv_id: str | None = None,
    focus: str | None = None,
    effort: str | None = None,
    model: str | None = None,
    timeout_sec: int | None = None,
    background: bool = False,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Run a zero-context read-only code review over repo or worktree diff."""
    harness_name, norm_role, cfg = resolve_target(to, role, store.repo_root)
    eff_effort = effort if effort is not None else (cfg.effort or "high")
    eff_model = model if model is not None else cfg.model
    eff_timeout = timeout_sec if timeout_sec is not None else cfg.timeout_sec

    review_root = store.repo_root
    base_sha = None
    if target_conv_id:
        target_conv = store.get_conversation(target_conv_id)
        review_root = Path(target_conv.worktree_path or target_conv.cwd)
        base_sha = target_conv.base_sha

    review_key = target_conv_id or f"{review_root}:HEAD"
    store.init_workspace()
    diff_stat, diff_excerpt = capture_git_diff(review_root, base_sha or "HEAD")
    conv_id = f"rev_{uuid.uuid4().hex[:8]}"
    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=conv_id,
        harness=harness_name,
        role=norm_role,
        mode="review",
        cwd=str(review_root),
        effort=eff_effort,
        model=eff_model,
        timeout_sec=eff_timeout,
        base_sha=base_sha,
        diff_stat=diff_stat,
        diff_excerpt=diff_excerpt,
        review_key=review_key,
        created_at=now,
        updated_at=now,
    )

    if not diff_stat.strip() and not diff_excerpt.strip():
        conv.harness = adapter_override.name if adapter_override else harness_name
        conv.verdict = "UNKNOWN"
        conv.revise_count = store.get_revise_count(review_key)
        conv.last_summary = conv.last_response = "No changes detected relative to the review base."
        store.write_response(conv)
        store.save_conversation(conv)
        return RelayOutcome(conversation=conv, verdict=conv.verdict, revise_count=conv.revise_count)

    focus_block = f"\nExtra focus requested by user:\n{focus.strip()}\n" if focus and focus.strip() else ""
    prompt = (
        "You are an independent read-only code reviewer with zero prior conversation context.\n"
        "Severity calibration:\n"
        "- Return PASS unless there is a concrete bug, logic regression, security/data-loss risk, or broken test/contract.\n"
        "- Do NOT reject for style nits, theoretical edge cases unlikely in practice, or unrequested refactors.\n"
        "- Line 1 of your reply MUST be exactly PASS or REVISE, followed by concise bullet points with file/line evidence.\n"
        f"{focus_block}\n"
        f"Diff stat:\n{diff_stat}\n\n"
        f"Diff excerpt:\n```diff\n{diff_excerpt}\n```"
    )

    run_id = f"review_{conv_id}"
    conv.original_prompt = prompt
    return _run_conversation(
        store, conv, prompt, background=background, run_id=run_id,
        sandbox="read-only", mode="review", adapter_override=adapter_override,
    )


def get_worktree_diff(store: TrioStore, conv_id: str) -> tuple[ConversationRecord, str, str]:
    conv = store.get_conversation(conv_id)
    target = Path(conv.worktree_path or conv.cwd)
    if not target.exists():
        return conv, conv.diff_stat, conv.diff_excerpt
    stat, excerpt = capture_git_diff(target, conv.base_sha or "HEAD")
    return conv, stat, excerpt


def cleanup_worktree(
    store: TrioStore, conv_id: str, *, delete_branch: bool = True, force: bool = False,
) -> dict[str, Any]:
    """Remove an isolated git worktree and optionally delete its temporary branch."""
    conv = refresh_worker_status(store, store.get_conversation(conv_id))
    if conv.status in IN_PROGRESS:
        raise RuntimeError(f"Worker {conv_id} is still running; check status before cleanup.")

    wt_path = Path(conv.worktree_path) if conv.worktree_path else None
    if wt_path:
        for active in store.active_runs_at(str(wt_path)):
            if refresh_worker_status(store, active).status in IN_PROGRESS:
                raise RuntimeError(f"Conversation {active.conv_id} is still running in this worktree; check status before cleanup.")
    branch_ref = f"refs/heads/{conv.branch_name}" if conv.branch_name else None
    branch_exists = bool(
        branch_ref and _git(store.repo_root, "show-ref", "--verify", "--quiet", branch_ref, check=False).returncode == 0
    )
    if not force:
        dirty_files: list[str] = []
        refs: list[str] = []
        if wt_path and wt_path.is_dir():
            entries = iter(_git(wt_path, "status", "--porcelain", "-z", "--untracked-files=all").stdout.split("\0"))
            for entry in entries:
                if entry:
                    dirty_files.append(entry[3:])
                    if "R" in entry[:2] or "C" in entry[:2]:
                        next(entries, None)  # The following path is the rename/copy source.
            refs.append(_git(wt_path, "rev-parse", "HEAD").stdout.strip())
        if branch_exists and branch_ref:
            refs.append(branch_ref)
        base_ref = conv.base_sha or "HEAD"
        main_head = _git(store.repo_root, "rev-parse", "--verify", "HEAD", check=False).stdout.strip()
        not_refs = [ref for ref in (base_ref, main_head) if ref]
        ahead_commits = int(_git(store.repo_root, "rev-list", "--count", *refs, "--not", *not_refs).stdout) if refs else 0
        if dirty_files or ahead_commits:
            return {
                "conv_id": conv_id,
                "cleaned": False,
                "dirty_files": dirty_files,
                "ahead_commits": ahead_commits,
                "hint": "Preserve any changes you need, then pass force=True to remove the worktree.",
            }

    removed_worktree = False
    deleted_branch = False
    notes: list[str] = []

    if wt_path:
        registered = wt_path.exists()
        if not registered:
            entries = _git(store.repo_root, "worktree", "list", "--porcelain", "-z").stdout.split("\0")
            registered = any(entry.startswith("worktree ") and Path(entry[9:]) == wt_path for entry in entries)
        if registered:
            args = ["--force"] if force else []
            proc = _git(store.repo_root, "worktree", "remove", *args, str(wt_path), check=False)
            if proc.returncode:
                notes.append(proc.stderr.strip() or proc.stdout.strip())
            removed_worktree = proc.returncode == 0
        else:
            removed_worktree = True

    if delete_branch and branch_exists and conv.branch_name and (not wt_path or removed_worktree):
        br_proc = _git(store.repo_root, "branch", "-D", conv.branch_name, check=False)
        deleted_branch = br_proc.returncode == 0
        if not deleted_branch:
            notes.append(br_proc.stderr.strip() or br_proc.stdout.strip())

    cleaned = (not wt_path or removed_worktree) and (not delete_branch or not branch_exists or deleted_branch)
    if cleaned:
        conv.cleaned = True
        conv.updated_at = utc_now_iso()
        store.save_conversation(conv)
    return {
        "conv_id": conv_id,
        "cleaned": cleaned,
        "worktree_path": conv.worktree_path,
        "branch_name": conv.branch_name,
        "removed_worktree": removed_worktree,
        "deleted_branch": deleted_branch,
        "notes": [n for n in notes if n],
    }
