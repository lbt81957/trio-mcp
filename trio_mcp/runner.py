"""Execute turns and manage background worker lifecycles."""

from __future__ import annotations

import json
import inspect
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from trio_mcp.acceptance import ACCEPTANCE_FAILED
from trio_mcp.adapters import AgyAdapter, ClaudeAdapter, CodexAdapter, TurnResult
from trio_mcp.adapters.base import HOST_LIMIT, host_limit_error
from trio_mcp.adapters.process import CREATE_NO_WINDOW, ORIGINAL_PYTHONPATH, SOURCE_ROOT
from trio_mcp.config import load_settings, run_defaults
from trio_mcp.delivery import (
    IN_PLACE_WARNING, check_in_place_retry, dispatch_prompt, dispatch_file_fingerprints,
    finish_dispatch, has_clean_diff, in_place_retry_state, in_place_warnings,
    needs_worktree_prep, remove_preparing_worktree, surface_acceptance_failure,
)
from trio_mcp.housekeeping import start_auto_gc
from trio_mcp.review import REVIEW_INSTRUCTION, parse_review_verdict
from trio_mcp.store import IN_PROGRESS, ConversationRecord, StoreBusyError, TrioStore, reject_legacy_blocks, utc_now_iso
from trio_mcp.workspace import remove_read_only, write_design_doc

logger = logging.getLogger(__name__)
EMPTY_RESPONSE_UNVERIFIED = "empty_response_unverified"
_REAL_TIME = time
if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _KERNEL32.OpenProcess.restype = wintypes.HANDLE
    _KERNEL32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    _KERNEL32.WaitForSingleObject.restype = wintypes.DWORD
    _KERNEL32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _KERNEL32.CloseHandle.restype = wintypes.BOOL


def apply_turn_result(conv: ConversationRecord, turn: TurnResult) -> None:
    if turn.denied_actions:
        warning = f"{conv.harness} denied_actions: {', '.join(dict.fromkeys(turn.denied_actions))}"
        if warning not in conv.warnings:
            conv.warnings.append(warning)
    conv.remote_session_id = turn.session_id or conv.remote_session_id
    conv.status = "timeout" if turn.timed_out else "done" if turn.ok else "failed"
    conv.last_summary = (turn.response_text or turn.raw_error or "")[:300]
    conv.last_response = turn.response_text
    conv.error = turn.raw_error
    conv.error_code = turn.error_code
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


def sandbox_for(conv: ConversationRecord) -> str:
    return "workspace-write" if conv.mode == "dispatch" and conv.design_doc is None else "read-only"


def _stream_tail(path: str | None) -> str:
    if path is None:
        return "(unavailable)"
    try:
        with Path(path).open("rb") as log:
            size = log.seek(0, os.SEEK_END)
            log.seek(max(0, size - 1800))
            return log.read().decode("utf-8", errors="replace").rstrip() or "(empty)"
    except OSError:
        return "(unavailable)"


def _empty_response_diagnostics(turn: TurnResult) -> str:
    exit_code = turn.returncode if turn.returncode is not None else "unknown"
    message = (
        f"{turn.adapter_name} completed with an empty response (exit code {exit_code}).\n"
        f"stdout tail:\n{_stream_tail(turn.stdout_log)}\n"
        f"stderr tail:\n{_stream_tail(turn.stderr_log)}"
    )
    if turn.denied_actions:
        message += f"\n{turn.adapter_name} denied_actions: {', '.join(dict.fromkeys(turn.denied_actions))}"
    if turn.cli_log:
        message += f"\n{turn.adapter_name} CLI log: {turn.cli_log}"
    return message


def job_stem(conv: ConversationRecord, run_id: str) -> str:
    return conv.conv_id if run_id == f"dispatch_{conv.conv_id}" else run_id


def _worker_temp_env(store: TrioStore, conv_id: str) -> dict[str, str]:
    path = store.tmp_dir / conv_id
    path.mkdir(parents=True, exist_ok=True)
    return dict.fromkeys(("TMP", "TEMP", "TMPDIR"), str(path))


def remove_worker_temp(store: TrioStore, conv_id: str) -> None:
    path = store.tmp_dir / conv_id
    try:
        resolved_root = store.tmp_dir.resolve()
        resolved_path = path.resolve()
        if resolved_root != store.tmp_dir or resolved_path != path or resolved_path.parent != resolved_root:
            raise OSError(f"Temporary directory resolves outside its expected location: {resolved_path}")
        shutil.rmtree(path, onerror=remove_read_only)
    except FileNotFoundError:
        pass
    except (OSError, RuntimeError) as exc:
        logger.warning("Could not remove worker temporary directory %s: %s", path, exc)


def execute_turn(
    store: TrioStore,
    conv: ConversationRecord,
    prompt: str,
    *,
    mode: str,
    session_id: str | None = None,
    adapter_override: Any | None = None,
    worker: bool = False,
) -> TurnResult:
    reject_legacy_blocks(conv)
    cwd = Path(conv.cwd)
    if not cwd.is_dir():
        raise RuntimeError(f"Working directory for {conv.conv_id} no longer exists: {cwd}")
    context_file = store.trio_dir / "context.md"
    if context_file.is_file():
        prompt = f"Repository context (auto-included)\n\n{context_file.read_text(encoding='utf-8')}\n\n{prompt}"
    if conv.mode == "dispatch":
        prompt = dispatch_prompt(prompt, conv)
    if conv.mode == "review":
        prompt = f"{prompt}\n\n{REVIEW_INSTRUCTION}"
    adapter = adapter_override or get_adapter(conv.harness)
    adapter_cwd = cwd
    if conv.design_doc is not None:
        if conv.mode != "dispatch" or conv.role != "design" or conv.worktree_path != str(cwd):
            raise ValueError("design_doc requires an isolated design worktree.")
        prompt += f"\n\nReturn only the complete document for {conv.design_doc}. The host will save it. Do not edit files."
        if prepare_cwd := getattr(adapter, "prepare_cwd", None):
            adapter_cwd = prepare_cwd(cwd=cwd, logs_dir=store.logs_dir, conv_id=conv.conv_id)
    use_worker_temp = worker or conv.mode == "dispatch"
    timeout = conv.timeout_sec
    if timeout is None:
        timeout = run_defaults(load_settings(store.repo_root), conv.mode, conv.harness).timeout_sec
    before = None
    retry_state = None
    if conv.mode == "dispatch" and not conv.worktree_path:
        before = dispatch_file_fingerprints(cwd)
        retry_state = in_place_retry_state(cwd)
    extra_env = {}
    try:
        if use_worker_temp:
            extra_env = {"extra_env": _worker_temp_env(store, conv.conv_id)}
        if conv.extra_read_dirs:
            extra_env["extra_read_dirs"] = conv.extra_read_dirs
        parameters = inspect.signature(adapter.run_turn).parameters
        if not any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
            extra_env = {key: value for key, value in extra_env.items() if key in parameters}
        turn = adapter.run_turn(
            prompt=prompt,
            cwd=adapter_cwd,
            sandbox=sandbox_for(conv),
            session_id=session_id,
            model=conv.model,
            effort=conv.effort,
            logs_dir=store.logs_dir,
            run_id=conv.run_id,
            timeout_sec=timeout,
            **extra_env,
        )
        if not turn.timed_out and turn.error_code is None:
            limit = host_limit_error(conv.harness, turn.response_text)
            if limit:
                turn.ok = False
                turn.error_code = HOST_LIMIT
                turn.raw_error = limit
        if conv.mode == "dispatch":
            try:
                if conv.design_doc is not None and turn.ok and not turn.timed_out:
                    if turn.response_text.strip():
                        write_design_doc(cwd, conv.design_doc, turn.response_text)
                    else:
                        turn.ok = False
                        turn.error_code = "empty_response"
                        turn.raw_error = _empty_response_diagnostics(turn)
                finish_dispatch(conv, turn, cwd, before, timeout, store.repo_root, retry_state=retry_state)
            except (OSError, RuntimeError, ValueError) as exc:
                turn.ok = False
                turn.raw_error = "\n".join(filter(None, (turn.raw_error, f"Could not collect dispatch results: {exc}")))
    finally:
        if use_worker_temp and not worker:
            remove_worker_temp(store, conv.conv_id)

    if conv.mode == "review":
        apply_review_result(conv, turn)
    else:
        if turn.ok and not turn.timed_out and not turn.response_text.strip():
            turn.response_text = ""
            if conv.mode == "dispatch" and not conv.worktree_path:
                conv.warnings.append(
                    f"{EMPTY_RESPONSE_UNVERIFIED}. Inspect the checkout for changes.\n{_empty_response_diagnostics(turn)}"
                )
            elif conv.mode == "ask" or (conv.worktree_path and has_clean_diff(conv)):
                turn.ok = False
                turn.error_code = "empty_response"
                turn.raw_error = _empty_response_diagnostics(turn)
        apply_turn_result(conv, turn)
        surface_acceptance_failure(conv)
    if mode == "reply":
        conv.turn_count += 1
    return turn


def _start_conversation(store: TrioStore, conv: ConversationRecord, mode: str, adapter_override=None) -> None:
    uses_worktree = conv.worktree_path or Path(conv.cwd).is_relative_to(store.worktrees_dir)
    with store.worktree_lock() if uses_worktree else nullcontext(), store.write_transaction():
        if mode != "reply" and conv.mode in {"ask", "review"}:
            adapter = adapter_override or get_adapter(conv.harness)
            if prepare_cwd := getattr(adapter, "prepare_cwd", None):
                conv.cwd = str(prepare_cwd(cwd=Path(conv.cwd), logs_dir=store.logs_dir, conv_id=conv.conv_id))
        cwd = Path(conv.cwd)
        if not cwd.is_dir():
            raise RuntimeError(f"Working directory for {conv.conv_id} no longer exists: {cwd}")
        if mode == "reply":
            latest = store.get_conversation(conv.conv_id)
            if conv.remote_session_id != latest.remote_session_id:
                raise RuntimeError(f"Conversation {conv.conv_id} changed before the reply could start; check status first.")
            conv.applied_at = latest.applied_at
            conv.applied_patch_hash = latest.applied_patch_hash
            conv.pending_ignored_paths = latest.pending_ignored_paths
        if conv.retry_of and conv.mode == "dispatch" and not conv.worktree_path:
            check_in_place_retry(store.get_conversation(conv.retry_of))
        if conv.mode == "dispatch" and not conv.worktree_path and not needs_worktree_prep(conv):
            conv.warnings = [warning for warning in conv.warnings if not warning.startswith(IN_PLACE_WARNING)]
            for active in store.active_runs_at(str(store.repo_root)):
                refresh_worker_status(store, active)
            conv.warnings.extend(in_place_warnings(store, conv))
        store.save_conversation(conv, start_reply=mode == "reply")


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
    mode: str,
    session_id: str | None = None,
) -> ConversationRecord:
    conv_id = conv.conv_id
    log_stem = job_stem(conv, run_id)
    job_file = store.logs_dir / f"{log_stem}.job.json"
    job_payload = {
        "harness": conv.harness,
        "role": conv.role,
        "prompt": prompt,
        "cwd": conv.cwd,
        "model": conv.model,
        "effort": conv.effort,
        "timeout_sec": conv.timeout_sec,
        "run_id": run_id,
        "sandbox": sandbox_for(conv),
        "mode": mode,
        "session_id": session_id,
        "status": "queued",
    }
    conv.status = "queued"
    conv.pid = None
    conv.run_id = run_id
    conv.error = conv.error_code = None
    conv.last_summary = f"Queued in background ({conv.harness})..."
    if needs_worktree_prep(conv):
        conv.last_summary = f"Queued for worktree and {conv.snapshot} snapshot preparation ({conv.harness})..."
    conv.updated_at = utc_now_iso()
    _start_conversation(store, conv, mode)
    job_payload["cwd"] = conv.cwd

    env = os.environ.copy()
    # Run the same checkout as the launcher, including when invoked from a worktree.
    python_path = env.get("PYTHONPATH")
    env[ORIGINAL_PYTHONPATH] = json.dumps(python_path)
    env["PYTHONPATH"] = os.pathsep.join((str(SOURCE_ROOT), python_path)) if python_path else str(SOURCE_ROOT)
    popen_kwargs: dict[str, Any] = {
        "cwd": str(store.repo_root),
        "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        # A detached launch would cause Windows to ignore the no-window flag.
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    else:
        popen_kwargs["start_new_session"] = True

    try:
        write_job_file(job_file, job_payload)
        env.update(_worker_temp_env(store, conv_id))
        with (store.logs_dir / f"{log_stem}.worker.log").open("wb") as log_file:
            log_file.write((conv.last_summary + "\n").encode("utf-8"))
            log_file.flush()
            proc = subprocess.Popen(
                [sys.executable, "-P", "-m", "trio_mcp.worker", str(store.repo_root), conv_id, str(job_file)],
                stdout=log_file,
                stderr=subprocess.STDOUT,
                **popen_kwargs,
            )
    except OSError as exc:
        remove_worker_temp(store, conv_id)
        with store.write_transaction():
            if store.fail_running_worker(conv_id, None, f"Could not launch background worker: {exc}"):
                failed = store.get_conversation(conv_id)
                finish_background_job(store, failed, job_file, job_payload)
                try:
                    store.write_response(failed)
                except OSError:
                    logger.exception("Could not write response file for %s", conv_id)
    else:
        try:
            store.set_worker_pid(conv_id, run_id, proc.pid)
            return store.get_conversation(conv_id)
        except StoreBusyError:
            # The job already exists. The worker also publishes its PID. A launch
            # error here could cause the caller to submit the same work twice.
            return conv
    return store.get_conversation(conv_id)


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        handle = _KERNEL32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: PID is gone
        try:
            return _KERNEL32.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0: process exited
        finally:
            _KERNEL32.CloseHandle(handle)

    try:
        # Reap exited children of a long-lived MCP server before probing their PIDs.
        return os.waitpid(pid, os.WNOHANG)[0] != pid
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A separate CLI process cannot reap a worker that is still a zombie under the MCP server.
    ps = next((Path(path) for path in ("/bin/ps", "/usr/bin/ps") if os.path.isfile(path)), None)
    if ps is not None and pid != os.getpid():
        try:
            result = subprocess.run(
                [str(ps), "-p", str(pid), "-o", "stat="], cwd=ps.parent, capture_output=True, check=False,
                creationflags=CREATE_NO_WINDOW, timeout=0.5,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        else:
            return not result.stdout.lstrip().startswith(b"Z")
    return True


def refresh_worker_status(store: TrioStore, conv: ConversationRecord) -> ConversationRecord:
    if conv.status in IN_PROGRESS and conv.pid is not None and not is_pid_alive(conv.pid):
        error = "Worker process exited unexpectedly (orphaned)"
        if store.read_only:
            latest = store.get_conversation(conv.conv_id)
            if latest.status in IN_PROGRESS and latest.pid == conv.pid and latest.run_id == conv.run_id:
                return latest.model_copy(update={
                    "status": "failed", "error": error, "last_summary": error, "last_response": "",
                    "verdict": "UNKNOWN" if latest.mode == "review" else latest.verdict,
                })
            conv = latest
        else:
            with store.write_transaction():
                changed = store.fail_running_worker(conv.conv_id, conv.pid, error)
                conv = store.get_conversation(conv.conv_id)
                if changed and conv.run_id:
                    job_file = store.logs_dir / f"{job_stem(conv, conv.run_id)}.job.json"
                    try:
                        payload = json.loads(job_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        payload = {}
                    remove_worker_temp(store, conv.conv_id)
                    finish_background_job(store, conv, job_file, payload if isinstance(payload, dict) else {})
    if conv.status not in IN_PROGRESS:
        # Older rows may only record failure in the nested acceptance result.
        surface_acceptance_failure(conv)
    return conv


def _process_tree_pids(pid: int) -> list[int]:
    children: dict[int, list[int]] = {}
    if os.name == "nt":
        class ProcessEntry(ctypes.Structure):
            _fields_ = [
                ("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                ("name", wintypes.WCHAR * 260),
            ]

        _KERNEL32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
        _KERNEL32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        for name in ("Process32FirstW", "Process32NextW"):
            function = getattr(_KERNEL32, name)
            function.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
            function.restype = wintypes.BOOL
        snapshot = _KERNEL32.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
        if snapshot == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = ProcessEntry()
            entry.size = ctypes.sizeof(entry)
            found = _KERNEL32.Process32FirstW(snapshot, ctypes.byref(entry))
            while found:
                children.setdefault(entry.parent, []).append(entry.pid)
                found = _KERNEL32.Process32NextW(snapshot, ctypes.byref(entry))
            if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            _KERNEL32.CloseHandle(snapshot)
    else:
        result = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid="], capture_output=True, check=True)
        for line in result.stdout.splitlines():
            child, parent = map(int, line.split())
            children.setdefault(parent, []).append(child)
    targets = [pid]
    seen = {pid}
    for parent in targets:
        for child in children.get(parent, []):
            if child not in seen:
                targets.append(child)
                seen.add(child)
    return targets


def _terminate_process_by_pid(pid: int) -> None:
    if pid <= 0 or pid == os.getpid():
        raise ValueError("Refusing to terminate an invalid or current process ID.")
    targets = _process_tree_pids(pid)
    if os.name == "nt":
        result = subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True,
            timeout=5, check=False, creationflags=CREATE_NO_WINDOW,
        )
        if result.returncode:
            # Restricted Windows tokens can block taskkill's process queries while
            # still allowing native snapshots and termination of our own children.
            for target in reversed(targets):
                try:
                    os.kill(target, signal.SIGTERM)
                except OSError:
                    if is_pid_alive(target):
                        raise
    else:
        # Harnesses start their own sessions. Include descendants outside the worker's group.
        for target in reversed(targets):
            try:
                if os.getpgid(target) == target:
                    os.killpg(target, signal.SIGKILL)
                else:
                    os.kill(target, signal.SIGKILL)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + 5
    while any(is_pid_alive(target) for target in targets):
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Worker {pid} did not stop after termination.")
        time.sleep(0.01)


def cancel_conversation(store: TrioStore, conv_id: str) -> ConversationRecord:
    # Stop the process before waiting for its worktree lock. Publish cancellation
    # in a short transaction so an in-flight preparation cannot restart the run.
    pending = store.get_conversation(conv_id)
    while True:
        if pending.status in IN_PROGRESS and pending.pid is not None:
            _terminate_process_by_pid(pending.pid)
        with store.write_transaction():
            conv = store.get_conversation(conv_id)
            if conv.status not in IN_PROGRESS:
                raise ValueError(f"Conversation {conv_id} is not in progress ({conv.status}).")
            if conv.run_id != pending.run_id:
                raise RuntimeError(f"Conversation {conv_id} changed during cancellation; check status first.")
            if conv.pid != pending.pid:
                # The launcher published a PID while cancellation was starting.
                # Stop that process outside SQLite before committing cancellation.
                pending = conv
                continue
            conv.status = "failed"
            conv.error_code = "cancelled"
            conv.error = conv.last_summary = conv.last_response = "Cancelled by user"
            conv.updated_at = utc_now_iso()
            if conv.mode == "review":
                conv.verdict = "UNKNOWN"
            store.save_conversation(conv)
        break
    if needs_worktree_prep(conv):
        remove_preparing_worktree(store, conv_id)
    remove_worker_temp(store, conv_id)
    store.write_response(conv)
    stem = job_stem(conv, conv.run_id) if conv.run_id else conv_id
    job_file = store.logs_dir / f"{stem}.job.json"
    try:
        payload = json.loads(job_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = {}
    finish_background_job(store, conv, job_file, payload if isinstance(payload, dict) else {})
    return conv


def _db_fingerprint(db_path: Path) -> tuple[int, int, int, int] | None:
    try:
        stat = os.stat(db_path)
    except FileNotFoundError:
        return None
    sizes = []
    for suffix in ("-wal", "-journal"):
        try:
            sizes.append(os.stat(f"{db_path}{suffix}").st_size)
        except FileNotFoundError:
            sizes.append(0)
    return stat.st_mtime_ns, stat.st_size, sizes[0], sizes[1]


def _wait_for_pid_or_sleep(pid: int | None, seconds: float) -> bool:
    if time is _REAL_TIME and os.name == "nt" and pid is not None and pid > 0 and pid != os.getpid():
        handle = _KERNEL32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: PID is gone
                return True
        else:
            try:
                result = _KERNEL32.WaitForSingleObject(handle, max(1, int(seconds * 1000)))
                if result == 0:  # WAIT_OBJECT_0
                    return True
                if result == 258:  # WAIT_TIMEOUT
                    return False
            finally:
                _KERNEL32.CloseHandle(handle)
    time.sleep(seconds)
    return False


def wait_for_conversation(
    store: TrioStore, conv_id: str, wait_sec: float, *, interval: float = 1,
) -> ConversationRecord:
    """Wait only for an explicit CLI wait request."""
    deadline = time.monotonic() + max(wait_sec, 0)
    conv = refresh_worker_status(store, store.get_conversation(conv_id))
    last_fp = _db_fingerprint(store.db_path)
    while conv.status in IN_PROGRESS:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if _wait_for_pid_or_sleep(conv.pid, min(interval, remaining)):
            last_fp = None
        fp = _db_fingerprint(store.db_path)
        if conv.pid is None or fp is None or fp != last_fp or not is_pid_alive(conv.pid):
            conv = refresh_worker_status(store, store.get_conversation(conv_id))
            last_fp = fp
    return conv


def read_log_tail(store: TrioStore, conv: ConversationRecord, tail_lines: int) -> str:
    if tail_lines <= 0:
        return ""
    if conv.error_code == "empty_response" and conv.error:
        # Include both captured streams even when a later worker log would hide them.
        return conv.error
    for warning in conv.warnings:
        if warning.startswith(EMPTY_RESPONSE_UNVERIFIED):
            return warning

    run_ids = [conv.run_id] if conv.run_id else [f"{conv.mode}_{conv.conv_id}"]
    if not conv.run_id and conv.turn_count > 1:
        run_ids.append(f"reply_{conv.conv_id}_t{conv.turn_count}")
    paths = [
        store.logs_dir / f"{run_id}.{kind}.log"
        for run_id in run_ids
        for kind in ("stdout", "stderr")
    ]
    worker_logs = [store.logs_dir / f"{run_id}.worker.log" for run_id in run_ids]
    if not conv.run_id or conv.run_id == f"dispatch_{conv.conv_id}":
        worker_logs.append(store.logs_dir / f"{conv.conv_id}.worker.log")

    tails = []
    for candidates in (worker_logs, paths):
        available = []
        for path in candidates:
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size:
                available.append((stat.st_mtime_ns, path))
        for _, path in sorted(available):
            try:
                with path.open("rb") as log_file:
                    size = log_file.seek(0, os.SEEK_END)
                    log_file.seek(max(0, size - max(65536, tail_lines * 1024)))
                    lines = log_file.read().decode("utf-8", "replace").splitlines()
                    chunks, delta_buf = [], []
                    for line in lines:
                        text, is_delta = _parse_log_line(line)
                        if not text:
                            continue
                        if is_delta:
                            delta_buf.append(text)
                        else:
                            if delta_buf:
                                chunks.append("".join(delta_buf))
                                delta_buf.clear()
                            chunks.append(text)
                    if delta_buf:
                        chunks.append("".join(delta_buf))
                    if chunks:
                        tails.append("\n".join(chunks))
            except OSError:
                continue
    return "\n".join("\n".join(tails).splitlines()[-tail_lines:])


def _parse_log_line(line: str) -> tuple[str, bool]:
    try:
        event = json.loads(line)
    except ValueError:
        return line, False
    if not isinstance(event, dict):
        return line, False
    kind = event.get("type") or event.get("event")
    if kind == "stream_event":
        delta = (event.get("event") or {}).get("delta") or {}
        return (delta.get("text", ""), True) if delta.get("type") == "text_delta" else ("", False)
    if kind == "step_update":
        step = event.get("step_update") or {}
        return (step.get("text_delta", ""), True) if step.get("step_type") == "agent_response" else ("", False)
    if kind == "result":
        result = event.get("result")
        text = result if isinstance(result, str) else str((result or {}).get("response") or (result or {}).get("error") or "")
        return text, False
    if kind in {"error", "turn.failed"}:
        error = event.get("error") or event.get("message") or kind
        return (str(error.get("message") or kind) if isinstance(error, dict) else str(error)), False
    if kind == "assistant":
        content = (event.get("message") or {}).get("content") or []
        return "\n".join(part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str)), False
    if kind == "item.completed":
        item = event.get("item") or {}
        if item.get("type") == "agent_message":
            return str(item.get("text") or ""), False
        if item.get("type") == "error":
            return str(item.get("message") or item.get("text") or "Item failed"), False
        return "", False
    if kind == "text_delta":
        return str(event.get("text") or (event.get("delta") or {}).get("text") or ""), True
    # Structured events without user-facing text are protocol metadata.
    return ("" if kind else line[:1000]), False


def apply_review_result(conv: ConversationRecord, turn: TurnResult) -> None:
    if turn.ok and not turn.timed_out and not turn.response_text.strip():
        turn.ok = False
        turn.response_text = ""
        turn.error_code = "empty_response"
        turn.raw_error = _empty_response_diagnostics(turn)
    apply_turn_result(conv, turn)
    verdict = parse_review_verdict(turn.response_text) if turn.ok and not turn.timed_out else "UNKNOWN"
    conv.verdict = verdict
    conv.last_summary = f"{verdict}: {conv.last_summary[:260]}"


class RelayOutcome(BaseModel):
    conversation: ConversationRecord
    turn: TurnResult | None = None
    diff_stat: str = ""
    diff_excerpt: str = ""
    verdict: str | None = None


def run_conversation(
    store: TrioStore,
    conv: ConversationRecord,
    prompt: str,
    *,
    background: bool,
    session_id: str | None = None,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    mode = "reply" if session_id else conv.mode
    run_id = f"{mode}_{conv.conv_id}"
    if session_id:
        run_id += f"_t{conv.turn_count + 1}"
        # A follow-up shares the conversation ID. Never publish the previous
        # turn's answer or verdict if this worker dies before producing one.
        conv.last_response = conv.last_summary = ""
        conv.verdict = None
        if conv.mode == "dispatch":
            conv.changed_paths = []
            conv.diff_stat = conv.diff_excerpt = ""
    if conv.mode == "dispatch":
        conv.acceptance = None
        conv.diff_status = "unknown"
        conv.warnings = [warning for warning in conv.warnings if not warning.startswith(EMPTY_RESPONSE_UNVERIFIED)]
        if conv.error_code == ACCEPTANCE_FAILED:
            conv.warnings = [warning for warning in conv.warnings if warning != conv.error]
    if background:
        conv = _launch_background_job(store, conv, prompt, run_id=run_id, mode=mode, session_id=session_id)
        turn = None
    else:
        conv.status = "running"
        conv.pid = None
        conv.run_id = run_id
        conv.error = conv.error_code = None
        _start_conversation(store, conv, mode, adapter_override)
        if mode == "dispatch" and adapter_override is None:
            start_auto_gc(store.repo_root)
        try:
            turn = execute_turn(
                store, conv, prompt, mode=mode,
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
        conversation=conv, turn=turn, diff_stat=conv.diff_stat, diff_excerpt=conv.diff_excerpt, verdict=conv.verdict,
    )
