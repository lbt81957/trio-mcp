"""Core three-harness relay: lossless ask/reply, sandboxed worktree dispatch, and calibrated review."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from trio_mcp._subprocess import CREATE_NO_WINDOW
from trio_mcp.acceptance import acceptance_args, run_acceptance
from trio_mcp.adapters import AgyAdapter, ClaudeAdapter, CodexAdapter, TurnResult
from trio_mcp.adapters.base import HOST_LIMIT, host_limit_error
from trio_mcp.adapters.process import ORIGINAL_PYTHONPATH, SOURCE_ROOT
from trio_mcp.config import allow_write_default, load_settings, run_defaults, setting_section, snapshot_limit
from trio_mcp.store import IN_PROGRESS, ConversationRecord, TrioStore, utc_now_iso
from trio_mcp.workspace import (
    CACHE_PATHSPECS,
    apply_file_blocks,
    apply_worker_patch,
    changed_git_paths,
    commit_snapshot,
    copy_ignored_file,
    file_fingerprints,
    forbidden_write_paths,
    git_patch,
    git_paths,
    git_root,
    git_run as _git,
    ignored_existing_paths,
    ignored_file_metadata,
    is_cache_artifact,
    matching_ignored_paths,
    outside_write_set,
    parse_file_blocks,
    remove_read_only,
    remove_legacy_worktree_excludes,
    review_files,
    untracked_paths,
    validate_write_set,
    worker_patch,
    write_sets_overlap,
)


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


logger = logging.getLogger(__name__)
REVIEW_INSTRUCTION = "End your FINAL message with a first line of exactly PASS or REVISE."
ACCEPTANCE_FAILED = "acceptance_failed"
EMPTY_RESPONSE_UNVERIFIED = "empty_response_unverified"
IGNORED_REPORT_LIMIT = 30
IN_PLACE_WARNING = "In-place dispatch overlaps with active worker "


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
    conv.error_code = turn.error_code
    conv.updated_at = utc_now_iso()


def _surface_acceptance_failure(conv: ConversationRecord) -> None:
    result = conv.acceptance
    if result is None or result.exit_code == 0 or conv.error_code in {ACCEPTANCE_FAILED, HOST_LIMIT}:
        return
    cmd = result.cmd
    if isinstance(cmd, list):
        cmd = subprocess.list2cmdline(cmd) if os.name == "nt" else shlex.join(cmd)
    command_line = " ".join(cmd.splitlines())
    conv.error_code = ACCEPTANCE_FAILED
    conv.error = f"Host acceptance failed (exit {result.exit_code}): {command_line}"
    conv.warnings.append(conv.error)
    conv.last_summary = f"ACCEPTANCE FAILED (exit {result.exit_code}). {conv.last_summary}"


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


def capture_git_diff(
    work_dir: Path, base_ref: str = "HEAD", *, ignored_outputs: list[str] | None = None,
) -> tuple[str, str]:
    """Capture committed and uncommitted changes relative to base_ref, plus untracked text."""
    if base_ref == "HEAD" and _git(work_dir, "rev-parse", "--verify", "HEAD", check=False).returncode:
        # An unborn branch has no HEAD. Compare against Git's empty tree.
        base_ref = _git(work_dir, "hash-object", "-t", "tree", os.devnull).stdout.strip()
    stat = _git(work_dir, "diff", "--stat", base_ref, "--", *CACHE_PATHSPECS).stdout
    diff_parts = [_git(
        work_dir, "diff", "--no-color", "--no-ext-diff", "--no-textconv", base_ref, "--", *CACHE_PATHSPECS,
    ).stdout]
    untracked = sorted(set(untracked_paths(work_dir)) | set(ignored_outputs or []))
    for rel in untracked:
        target = work_dir / rel
        if not target.is_symlink() and target.is_file():
            with target.open(encoding="utf-8", errors="replace") as file:
                preview = file.read(2500)
            diff_parts.append(f"\n--- /dev/null\n+++ b/{rel}\n{preview}\n")
    status = [f"?? {rel}" for rel in untracked]
    return "\n".join(status + ([stat.strip()] if stat else [])), _diff_excerpt("".join(diff_parts))


def _diff_excerpt(diff: str, limit: int = 16_000) -> str:
    if len(diff) > limit:
        notice = f"\n[TRUNCATED diff from {len(diff)} characters]"
        return diff[:limit - len(notice)] + notice
    return diff


def _create_isolated_worktree(
    store: TrioStore, conv_id: str, snapshot: str, limit: int,
) -> tuple[Path, str, str, str, str | None, list[str]]:
    worktree_dir = (store.worktrees_dir / conv_id).resolve()
    branch_name = f"trio/{conv_id}"
    source = git_root(store.repo_root)
    base_sha = _git(source, "rev-parse", "HEAD").stdout.strip()
    remove_legacy_worktree_excludes(source)
    if snapshot == "working":
        untracked = untracked_paths(source)
        patch = git_patch(source, base_sha)
    _git(source, "worktree", "add", "-b", branch_name, str(worktree_dir), base_sha)
    if snapshot == "head":
        return worktree_dir, branch_name, base_sha, base_sha, None, []
    try:
        snapshot_sha, overlay_hash, skipped = commit_snapshot(source, worktree_dir, base_sha, patch, untracked, limit)
    except (OSError, RuntimeError, ValueError) as exc:
        removed = _git(source, "worktree", "remove", "--force", str(worktree_dir), check=False)
        if removed.returncode == 0:
            _git(source, "branch", "-D", branch_name, check=False)
        raise RuntimeError(f"Could not build working snapshot: {exc}") from exc
    return worktree_dir, branch_name, base_sha, snapshot_sha, overlay_hash, skipped


def _comparison_base(conv: ConversationRecord) -> str:
    return conv.snapshot_sha or conv.base_sha or "HEAD"


def _worktree_changes(cwd: Path, base: str) -> set[str]:
    # A working file can match the base even when its staged version differs.
    staged = git_paths(
        cwd, "diff", "--cached", "--name-only", "--no-renames", "--ignore-submodules=none", base, "--", *CACHE_PATHSPECS,
    )
    return set(staged) | set(changed_git_paths(cwd, base)) | set(changed_git_paths(cwd, base, "HEAD"))


def _sandbox_for(conv: ConversationRecord) -> str:
    return "workspace-write" if conv.mode == "dispatch" and conv.write_mode == "direct" else "read-only"


def _has_clean_diff(conv: ConversationRecord) -> bool:
    return conv.diff_status == "clean" and not (conv.changed_paths or conv.diff_stat or conv.diff_excerpt)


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


def _dispatch_prompt(prompt: str, conv: ConversationRecord) -> str:
    if conv.write_set is not None:
        prompt += f"\n\nPreferred write paths (repository-relative globs): {json.dumps(conv.write_set)}"
    if conv.extra_read_dirs:
        directories = "\n".join(conv.extra_read_dirs)
        prompt += f"\n\nUse the following directories for read-only input, including when using Bash:\n{directories}"
    if conv.write_mode == "blocks":
        prompt += (
            "\n\nUse read-only tools. Return each new or updated UTF-8 text file as a complete file "
            "in your final response. Start a line with <<<FILE path>>> using its repository-relative path. "
            "On the following lines include the full contents, then end with <<<END>>> on its own line. "
            "Trio will apply the file blocks and report changes outside the preferred paths."
        )
    return prompt


def _dispatch_file_fingerprints(conv: ConversationRecord, cwd: Path, *, before_blocks: bool = False) -> dict | None:
    try:
        return file_fingerprints(cwd, include_ignored=conv.write_mode == "blocks")
    except (OSError, RuntimeError):
        if before_blocks:
            raise
        logger.debug("Could not fingerprint in-place dispatch in %s", cwd, exc_info=True)
        return None


def _in_place_retry_state(cwd: Path, conv: ConversationRecord) -> tuple[str, set[str], dict[str, tuple[int, ...]]] | None:
    # Direct dispatches normally report Git-visible changes. Also check ignored files and
    # the index before replaying a host-limit failure in the user's checkout.
    try:
        head = _git(cwd, "rev-parse", "--verify", "HEAD", check=False).stdout
        staged = set(git_paths(cwd, "ls-files", "--stage", "--", *CACHE_PATHSPECS))
        ignored = ignored_file_metadata(cwd) if conv.write_mode == "direct" else {}
        return head, staged, ignored
    except (OSError, RuntimeError):
        logger.debug("Could not verify in-place retry state in %s", cwd, exc_info=True)
        return None


def _finish_dispatch(
    conv: ConversationRecord, turn: TurnResult, cwd: Path, before: dict | None, timeout: int, repo_root: Path,
    *, retry_state: tuple[str, set[str], dict[str, tuple[int, ...]]] | None = None,
) -> None:
    conv.changed_paths = []
    conv.diff_stat = conv.diff_excerpt = ""
    conv.diff_status = "unknown"
    conv.write_set_violations = []
    conv.warnings = [warning for warning in conv.warnings if not warning.startswith((
        "Write-set violations: ", "Included Git-ignored file blocks: ", "The worker returned no FILE blocks.",
        "Could not determine dispatch diff",
    ))]
    block_paths = []
    block_diff = ""
    if conv.write_mode == "blocks" and turn.ok and not turn.timed_out:
        try:
            blocks = {rel: data for rel, data in parse_file_blocks(turn.response_text).items() if not is_cache_artifact(rel)}
            if blocks:
                conv.write_set_violations = forbidden_write_paths(cwd, list(blocks))
                if conv.write_set_violations:
                    raise ValueError(f"FILE blocks contain reserved or unsafe paths: {', '.join(conv.write_set_violations)}")
                block_paths, block_diff = apply_file_blocks(cwd, blocks, before)
                conv.block_paths = sorted(set(conv.block_paths) | set(block_paths))
            else:
                conv.warnings.append("The worker returned no FILE blocks.")
        except (OSError, ValueError) as exc:
            turn.ok = False
            turn.raw_error = str(exc)
    if conv.accept_cmd:
        conv.acceptance = run_acceptance(conv.accept_cmd, cwd, timeout, repo_root)
    ignored_outputs = ignored_existing_paths(cwd, conv.block_paths if conv.worktree_path else block_paths)
    if ignored_outputs:
        conv.warnings.append(f"Included Git-ignored file blocks: {', '.join(ignored_outputs)}")
    base = conv.snapshot_sha or conv.base_sha
    if conv.worktree_path and base:
        try:
            conv.changed_paths = sorted(_worktree_changes(cwd, base) | set(ignored_outputs))
            conv.diff_stat, conv.diff_excerpt = capture_git_diff(cwd, base, ignored_outputs=ignored_outputs)
        except (OSError, RuntimeError) as exc:
            logger.debug("Could not collect worktree diff in %s: %s", cwd, exc, exc_info=True)
        else:
            conv.diff_status = "changed" if conv.changed_paths or conv.diff_stat or conv.diff_excerpt else "clean"
    elif not conv.worktree_path and before is not None:
        after = _dispatch_file_fingerprints(conv, cwd)
        if after is not None:
            observed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
            head_changed = False
            verified = True
            if turn.error_code == HOST_LIMIT:
                after_retry = _in_place_retry_state(cwd, conv)
                verified = retry_state is not None and after_retry is not None
                if retry_state is not None and after_retry is not None:
                    old_head, old_index, old_ignored = retry_state
                    new_head, new_index, new_ignored = after_retry
                    head_changed = old_head != new_head
                    observed.update(entry.split("\t", 1)[1] for entry in old_index ^ new_index)
                    observed.update(
                        path for path in old_ignored.keys() | new_ignored.keys() if old_ignored.get(path) != new_ignored.get(path)
                    )
            conv.changed_paths = sorted(observed | set(block_paths))
            conv.diff_stat = "\n".join(conv.changed_paths)
            conv.diff_excerpt = _diff_excerpt(block_diff)
            if conv.changed_paths or head_changed:
                conv.diff_status = "changed"
            elif verified:
                conv.diff_status = "clean"
    if conv.diff_status == "unknown":
        conv.warnings.append("Could not determine dispatch diff. Inspect the working directory for changes.")
    conv.write_set_violations = sorted(
        set(conv.write_set_violations) | set(outside_write_set(cwd, conv.changed_paths, conv.write_set))
    )
    if conv.write_set_violations:
        conv.warnings.append(f"Write-set violations: {', '.join(conv.write_set_violations)}")


def _job_stem(conv: ConversationRecord, run_id: str) -> str:
    return conv.conv_id if run_id == f"dispatch_{conv.conv_id}" else run_id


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
        shutil.rmtree(path, onerror=remove_read_only)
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
    if conv.mode == "dispatch":
        prompt = _dispatch_prompt(prompt, conv)
    if conv.mode == "review":
        prompt = f"{prompt}\n\n{REVIEW_INSTRUCTION}"
    adapter = adapter_override or get_adapter(conv.harness)
    use_worker_temp = worker or conv.mode == "dispatch"
    timeout = conv.timeout_sec
    if timeout is None:
        timeout = run_defaults(load_settings(store.repo_root), conv.mode, conv.harness).timeout_sec
    before = None
    retry_state = None
    blocks_mode = conv.mode == "dispatch" and conv.write_mode == "blocks"
    if conv.mode == "dispatch" and not conv.worktree_path:
        before = _dispatch_file_fingerprints(conv, cwd, before_blocks=blocks_mode)
        retry_state = _in_place_retry_state(cwd, conv)
    extra_env = {}
    try:
        if use_worker_temp:
            extra_env = {"extra_env": _worker_temp_env(store, conv.conv_id)}
        if blocks_mode and isinstance(adapter, (ClaudeAdapter, AgyAdapter)):
            extra_env["restricted_tools"] = True
        if conv.extra_read_dirs and isinstance(adapter, ClaudeAdapter):
            extra_env["extra_read_dirs"] = conv.extra_read_dirs
        if blocks_mode and isinstance(adapter, AgyAdapter):
            safe_workspace = store.scratch_ctx_dir / f"agy_{conv.conv_id}"
            extra_env["safe_workspace"] = safe_workspace
            if session_id and not safe_workspace.is_dir():
                # An older session may still point at the original checkout.
                prompt = (
                    f"Previous request:\n{conv.original_prompt or ''}\n\n"
                    f"Previous response:\n{conv.last_response}\n\nFollow-up:\n{prompt}"
                )
                session_id = None
        if (
            isinstance(adapter, AgyAdapter) and conv.mode != "dispatch" and conv.clean_context
            and cwd.parent == store.scratch_ctx_dir and cwd.resolve() == cwd
        ):
            extra_env["allow_scratch_writes"] = True
            extra_env["extra_env"] = dict.fromkeys(("TMP", "TEMP", "TMPDIR"), str(cwd))
        turn = adapter.run_turn(
            prompt=prompt,
            cwd=cwd,
            sandbox=sandbox,
            session_id=session_id,
            model=conv.model,
            effort=conv.effort,
            logs_dir=store.logs_dir,
            run_id=run_id,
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
                _finish_dispatch(conv, turn, cwd, before, timeout, store.repo_root, retry_state=retry_state)
            except (OSError, RuntimeError) as exc:
                turn.ok = False
                turn.raw_error = "\n".join(filter(None, (turn.raw_error, f"Could not collect dispatch results: {exc}")))
    finally:
        if use_worker_temp and not worker:
            _remove_worker_temp(store, conv.conv_id)

    conv.harness = adapter.name
    if conv.mode == "review":
        apply_review_result(store, conv, turn, conv.review_key or f"{cwd}:HEAD")
    else:
        if turn.ok and not turn.timed_out and not turn.response_text.strip():
            turn.response_text = ""
            if conv.mode == "dispatch" and not conv.worktree_path:
                conv.warnings.append(
                    f"{EMPTY_RESPONSE_UNVERIFIED}. Inspect the checkout for changes.\n{_empty_response_diagnostics(turn)}"
                )
            elif conv.mode == "ask" or (conv.worktree_path and _has_clean_diff(conv)):
                turn.ok = False
                turn.error_code = "empty_response"
                turn.raw_error = _empty_response_diagnostics(turn)
        apply_turn_result(conv, turn)
        _surface_acceptance_failure(conv)
    if mode == "reply":
        conv.turn_count += 1
    return turn


def _start_conversation(store: TrioStore, conv: ConversationRecord, mode: str) -> None:
    with store.write_transaction():
        cwd = Path(conv.cwd)
        if mode in {"ask", "review"} and conv.clean_context and cwd == store.scratch_ctx_dir / conv.conv_id:
            cwd.mkdir(exist_ok=True)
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
            _check_in_place_retry(store.get_conversation(conv.retry_of))
        if conv.mode == "dispatch" and not conv.worktree_path:
            conv.warnings = [warning for warning in conv.warnings if not warning.startswith(IN_PLACE_WARNING)]
            conv.warnings.extend(_in_place_warnings(store, conv))
        store.save_conversation(conv, start_reply=mode == "reply")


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
    if conv.mode == "dispatch":
        conv.acceptance = None
        conv.diff_status = "unknown"
        conv.warnings = [warning for warning in conv.warnings if not warning.startswith(EMPTY_RESPONSE_UNVERIFIED)]
        if conv.error_code == ACCEPTANCE_FAILED:
            conv.warnings = [warning for warning in conv.warnings if warning != conv.error]
            conv.last_summary = conv.last_response[:300]
    if background:
        return _launch_background_job(
            store, conv, prompt, run_id=run_id, sandbox=sandbox, mode=mode, session_id=session_id,
        )
    conv.status = "running"
    conv.pid = None
    conv.run_id = run_id
    conv.error = conv.error_code = None
    _start_conversation(store, conv, mode)
    if mode == "dispatch" and adapter_override is None:
        from trio_mcp.housekeeping import start_auto_gc

        start_auto_gc(store.repo_root)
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
    conv.error = conv.error_code = None
    conv.last_summary = f"Queued in background ({conv.harness}, effort={conv.effort})..."
    conv.updated_at = utc_now_iso()
    _start_conversation(store, conv, mode)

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
        with store.write_transaction():
            if store.fail_running_worker(conv_id, None, f"Could not launch background worker: {exc}"):
                failed = store.get_conversation(conv_id)
                finish_background_job(store, failed, job_file, job_payload)
                try:
                    store.write_response(failed)
                except OSError:
                    logger.exception("Could not write response file for %s", conv_id)
    else:
        store.set_worker_pid(conv_id, run_id, proc.pid)
    return RelayOutcome(conversation=store.get_conversation(conv_id))


def ask_peer(
    store: TrioStore,
    *,
    prompt: str,
    to: str = "codex",
    effort: str | None = None,
    model: str | None = None,
    clean_context: bool | None = None,
    timeout_sec: int | None = None,
    background: bool = False,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Consult another AI harness read-only."""
    harness_name = to.strip().lower()
    cfg = run_defaults(load_settings(store.repo_root), "ask", harness_name)
    use_clean = cfg.clean_context if clean_context is None else clean_context
    eff_effort = effort if effort is not None else cfg.effort
    eff_model = model if model is not None else cfg.model
    eff_timeout = timeout_sec if timeout_sec is not None else cfg.timeout_sec

    conv_id = f"conv_{uuid.uuid4().hex[:8]}"
    run_id = f"ask_{conv_id}"

    store.init_workspace()
    target_cwd = store.repo_root
    if use_clean:
        target_cwd = (store.scratch_ctx_dir / conv_id).resolve()

    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=conv_id,
        harness=harness_name,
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


def _check_write_dispatch(harness: str, allowed: bool) -> list[str]:
    if os.name != "nt" or harness not in {"claude", "agy"}:
        return []
    if not allowed:
        raise PermissionError(f"Unsandboxed writes for {harness} on Windows are disabled by allow_unsandboxed_write.")
    return [f"{harness} has no OS write sandbox on Windows; writes are checked by write_set/snapshot guards"]


def _in_place_warnings(store: TrioStore, conv: ConversationRecord) -> list[str]:
    warnings = []
    for active in store.active_runs_at(str(store.repo_root)):
        if active.worktree_path or active.mode != "dispatch" or active.conv_id == conv.conv_id:
            continue
        if conv.write_set and active.write_set and not write_sets_overlap(conv.write_set, active.write_set):
            continue
        if refresh_worker_status(store, active).status in IN_PROGRESS:
            warnings.append(f"{IN_PLACE_WARNING}{active.conv_id} in this repository.")
    return warnings


def _resolve_extra_read_dirs(directories: list[str], worker_dir: Path) -> list[str]:
    resolved = []
    for directory in directories:
        path = Path(directory)
        if not path.is_absolute() or path.as_posix().startswith("//"):
            raise ValueError(f"extra_read_dirs requires an absolute local directory: {directory!r}")
        path = path.resolve()
        if not path.is_dir() or path.as_posix().startswith("//"):
            raise ValueError(f"extra_read_dirs requires an existing local directory: {directory!r}")
        if worker_dir.is_relative_to(path):
            raise ValueError(f"extra_read_dirs cannot contain the dispatch working directory: {directory!r}")
        resolved.append(str(path))
    return list(dict.fromkeys(resolved))


def dispatch_peer(
    store: TrioStore,
    *,
    prompt: str,
    to: str = "codex",
    use_worktree: bool = True,
    effort: str | None = None,
    model: str | None = None,
    timeout_sec: int | None = None,
    background: bool = False,
    allow_unsandboxed_write: bool | None = None,
    snapshot: str = "head",
    write_set: list[str] | None = None,
    write_mode: str | None = None,
    accept_cmd: str | list[str] | None = None,
    extra_read_dirs: list[str] | None = None,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Dispatch a coding task into an isolated git worktree (sync or detached background job)."""
    harness_name = to.strip().lower()
    if snapshot not in {"head", "working"} or (snapshot == "working" and not use_worktree):
        raise ValueError("snapshot must be 'head' or 'working', and 'working' requires a worktree.")
    settings = load_settings(store.repo_root)
    cfg = run_defaults(settings, "dispatch", harness_name)
    dispatch = setting_section(settings, "dispatch")
    options = dispatch | setting_section(dispatch, harness_name)
    if write_mode is None:
        write_mode = options.get("write_mode", "direct")
    if extra_read_dirs is None:
        extra_read_dirs = options.get("extra_read_dirs", [])
    if not isinstance(extra_read_dirs, list) or any(not isinstance(path, str) for path in extra_read_dirs):
        raise ValueError("extra_read_dirs must be a list of directory paths.")
    if write_mode not in {"direct", "blocks"}:
        raise ValueError("write_mode must be 'direct' or 'blocks'.")
    write_set = validate_write_set(write_set)
    warnings = []
    if write_mode == "direct":
        if allow_unsandboxed_write is None:
            allow_unsandboxed_write = allow_write_default(settings, harness_name)
        warnings.extend(_check_write_dispatch(harness_name, allow_unsandboxed_write))
    if accept_cmd is None:
        accept_cmd = setting_section(settings, "acceptance").get("cmd")
    if accept_cmd is not None and not acceptance_args(accept_cmd):
        accept_cmd = None
    eff_effort = effort if effort is not None else cfg.effort
    eff_model = model if model is not None else cfg.model
    eff_timeout = timeout_sec if timeout_sec is not None else cfg.timeout_sec

    conv_id = f"wrk_{uuid.uuid4().hex[:8]}"
    run_id = f"dispatch_{conv_id}"
    read_dirs = []
    if extra_read_dirs:
        if harness_name != "claude" or write_mode != "direct":
            raise ValueError("extra_read_dirs is supported for direct Claude dispatch.")
        worker_dir = (store.worktrees_dir / conv_id).resolve() if use_worktree else store.repo_root
        read_dirs = _resolve_extra_read_dirs(extra_read_dirs, worker_dir)

    store.init_workspace()
    worktree_path: Path | None = None
    branch_name: str | None = None
    base_sha: str | None = None
    snapshot_sha: str | None = None
    overlay_hash: str | None = None
    skipped_paths: list[str] = []
    target_cwd = store.repo_root
    if use_worktree:
        limit = snapshot_limit(settings) if snapshot == "working" else 0
        with store.write_transaction():
            worktree_path, branch_name, base_sha, snapshot_sha, overlay_hash, skipped_paths = _create_isolated_worktree(
                store, conv_id, snapshot, limit,
            )
        if skipped_paths:
            warnings.append(f"Working snapshot skipped files over the {limit}-byte untracked budget: {', '.join(skipped_paths)}")
        target_cwd = worktree_path

    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=conv_id,
        harness=harness_name,
        mode="dispatch",
        cwd=str(target_cwd),
        worktree_path=str(worktree_path) if worktree_path else None,
        branch_name=branch_name,
        base_sha=base_sha,
        snapshot=snapshot if use_worktree else None,
        snapshot_sha=snapshot_sha,
        snapshot_overlay_hash=overlay_hash,
        snapshot_skipped_paths=skipped_paths,
        write_set=write_set,
        write_mode=write_mode,
        extra_read_dirs=read_dirs,
        warnings=warnings,
        accept_cmd=accept_cmd,
        effort=eff_effort,
        model=eff_model,
        timeout_sec=eff_timeout,
        run_id=run_id,
        original_prompt=prompt,
        allow_unsandboxed_write=bool(allow_unsandboxed_write),
        created_at=now,
        updated_at=now,
    )
    return _run_conversation(
        store, conv, prompt, background=background, run_id=run_id,
        sandbox=_sandbox_for(conv), mode="dispatch", adapter_override=adapter_override,
    )


def _check_worktree_retry(store: TrioStore, original: ConversationRecord, worktree_path: str) -> None:
    if not _has_clean_diff(original):
        if original.changed_paths or original.diff_stat or original.diff_excerpt or original.diff_status == "changed":
            raise ValueError(f"Cannot retry {original.conv_id} because its saved diff contains changes.")
        raise ValueError(f"Cannot retry {original.conv_id} without a verified clean saved diff.")
    base = original.snapshot_sha or original.base_sha
    if not base:
        raise ValueError(f"Cannot verify the worktree for {original.conv_id} without its saved base.")
    cwd = Path(worktree_path).resolve()
    if cwd != Path(original.cwd).resolve() or git_root(cwd) != cwd:
        raise ValueError(f"Cannot verify the recorded worktree for {original.conv_id}.")
    for active in store.active_runs_at(worktree_path):
        if refresh_worker_status(store, active).status in IN_PROGRESS:
            raise RuntimeError(f"Conversation {active.conv_id} is still running in this worktree.")
    if _worktree_changes(cwd, base):
        raise ValueError(f"Cannot retry {original.conv_id} because its worktree has changes relative to its saved base.")


def _check_in_place_retry(original: ConversationRecord) -> None:
    if original.status != "failed" or original.error_code != HOST_LIMIT or not _has_clean_diff(original):
        raise ValueError(
            f"Cannot retry in-place dispatch {original.conv_id} without a host-limit failure and a verified clean diff. "
            "Inspect the checkout for changes and submit a new dispatch for the remaining work."
        )


def retry_peer(
    store: TrioStore,
    *,
    conv_id: str,
    timeout_sec: int | None = None,
    background: bool = True,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Replay the first prompt in a new session."""
    original = refresh_worker_status(store, store.get_conversation(conv_id))
    empty_done = original.status == "done" and not original.last_response.strip()
    if original.mode == "dispatch" and not original.worktree_path:
        _check_in_place_retry(original)
    if original.status not in {"failed", "timeout"} and not empty_done:
        raise ValueError(f"Conversation {conv_id} must be failed, timed out, or completed without output to retry.")
    fresh_scratch = original.mode in {"ask", "review"} and original.clean_context
    if original.cleaned or (not fresh_scratch and not Path(original.cwd).is_dir()):
        raise RuntimeError(f"Working directory for {conv_id} no longer exists or has been cleaned up: {original.cwd}")
    if original.mode == "dispatch" and original.worktree_path:
        _check_worktree_retry(store, original, original.worktree_path)
    warnings = []
    if _sandbox_for(original) == "workspace-write":
        allowed = original.allow_unsandboxed_write or allow_write_default(load_settings(store.repo_root), original.harness)
        warnings.extend(_check_write_dispatch(original.harness, allowed))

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

    if original.snapshot_skipped_paths:
        warnings.append(f"Working snapshot skipped untracked files: {', '.join(original.snapshot_skipped_paths)}")
    prefix = {"ask": "conv", "dispatch": "wrk", "review": "rev"}[original.mode]
    new_id = f"{prefix}_{uuid.uuid4().hex[:8]}"
    retry_cwd = original.cwd
    if fresh_scratch:
        scratch = store.scratch_ctx_dir / new_id
        retry_cwd = str(scratch.resolve())
    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=new_id, harness=original.harness, mode=original.mode,
        cwd=retry_cwd, worktree_path=original.worktree_path, branch_name=original.branch_name,
        clean_context=original.clean_context, base_sha=original.base_sha, effort=original.effort,
        model=original.model, timeout_sec=timeout_sec if timeout_sec is not None else original.timeout_sec,
        diff_stat=original.diff_stat if original.mode == "review" else "",
        diff_excerpt=original.diff_excerpt if original.mode == "review" else "",
        original_prompt=prompt, review_key=review_key, retry_of=conv_id,
        allow_unsandboxed_write=original.allow_unsandboxed_write, created_at=now, updated_at=now,
        snapshot=original.snapshot, snapshot_sha=original.snapshot_sha, snapshot_overlay_hash=original.snapshot_overlay_hash,
        snapshot_skipped_paths=original.snapshot_skipped_paths, block_paths=original.block_paths,
        write_set=original.write_set, write_mode=original.write_mode, accept_cmd=original.accept_cmd,
        extra_read_dirs=original.extra_read_dirs,
        warnings=warnings,
    )
    if conv.timeout_sec is None:
        conv.timeout_sec = run_defaults(load_settings(store.repo_root), conv.mode, conv.harness).timeout_sec
    return _run_conversation(
        store, conv, prompt, background=background, run_id=f"{conv.mode}_{new_id}",
        sandbox=_sandbox_for(conv),
        mode=conv.mode, adapter_override=adapter_override,
    )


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
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError:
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
                    "status": "failed", "error": error, "last_summary": error,
                    "verdict": "UNKNOWN" if latest.mode == "review" else latest.verdict,
                })
            conv = latest
        else:
            with store.write_transaction():
                changed = store.fail_running_worker(conv.conv_id, conv.pid, error)
                conv = store.get_conversation(conv.conv_id)
                if changed and conv.run_id:
                    job_file = store.logs_dir / f"{_job_stem(conv, conv.run_id)}.job.json"
                    try:
                        payload = json.loads(job_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        payload = {}
                    _remove_worker_temp(store, conv.conv_id)
                    finish_background_job(store, conv, job_file, payload if isinstance(payload, dict) else {})
    if conv.status not in IN_PROGRESS:
        # Older rows may only record failure in the nested acceptance result.
        _surface_acceptance_failure(conv)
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
    with store.write_transaction():
        conv = refresh_worker_status(store, store.get_conversation(conv_id))
        if conv.status not in IN_PROGRESS:
            raise ValueError(f"Conversation {conv_id} is not in progress ({conv.status}).")
        if conv.pid is not None:
            _terminate_process_by_pid(conv.pid)
        _remove_worker_temp(store, conv_id)
        conv.status = "failed"
        conv.error_code = "cancelled"
        conv.error = conv.last_summary = conv.last_response = "Cancelled by user"
        conv.updated_at = utc_now_iso()
        if conv.mode == "review":
            conv.verdict = "UNKNOWN"
        store.write_response(conv)
        stem = _job_stem(conv, conv.run_id) if conv.run_id else conv_id
        job_file = store.logs_dir / f"{stem}.job.json"
        try:
            payload = json.loads(job_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {}
        finish_background_job(store, conv, job_file, payload if isinstance(payload, dict) else {})
        store.save_conversation(conv)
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
    on_tick: Callable[[ConversationRecord, float], None] | None = None,
) -> ConversationRecord:
    started = time.monotonic()
    deadline = started + max(wait_sec, 0)
    last_tick = started
    conv = refresh_worker_status(store, store.get_conversation(conv_id))
    last_fp = _db_fingerprint(store.db_path)
    while True:
        now = time.monotonic()
        remaining = deadline - now
        if conv.status not in IN_PROGRESS or remaining <= 0:
            return conv
        if on_tick is not None and now - last_tick >= 5:
            on_tick(conv, now - started)
            last_tick = now
        sleep_sec = min(interval, remaining)
        if on_tick is not None:
            sleep_sec = min(sleep_sec, max(0, last_tick + 5 - time.monotonic()))
        if _wait_for_pid_or_sleep(conv.pid, sleep_sec):
            last_fp = None
        fp = _db_fingerprint(store.db_path)
        if conv.pid is None or fp is None or fp != last_fp or not is_pid_alive(conv.pid):
            conv = refresh_worker_status(store, store.get_conversation(conv_id))
            last_fp = fp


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

    for candidates in (paths, worker_logs):
        available = []
        for path in candidates:
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size:
                available.append((stat.st_mtime_ns, path))
        for _, path in sorted(available, reverse=True):
            try:
                with path.open("rb") as log_file:
                    size = log_file.seek(0, os.SEEK_END)
                    log_file.seek(max(0, size - max(16384, tail_lines * 256)))
                    return "".join(log_file.read().decode("utf-8", "replace").splitlines(keepends=True)[-tail_lines:])
            except OSError:
                continue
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
    """Continue a conversation in its original mode."""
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

    sandbox = _sandbox_for(conv)
    eff_effort = effort if effort is not None else conv.effort
    eff_model = model if model is not None else conv.model
    eff_timeout = timeout_sec if timeout_sec is not None else conv.timeout_sec
    if eff_timeout is None or eff_effort is None:
        defaults = run_defaults(load_settings(store.repo_root), conv.mode, conv.harness)
        if eff_effort is None:
            eff_effort = defaults.effort
        if eff_timeout is None:
            eff_timeout = defaults.timeout_sec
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
    if turn.ok and not turn.timed_out and not turn.response_text.strip():
        turn.ok = False
        turn.response_text = ""
        turn.error_code = "empty_response"
        turn.raw_error = _empty_response_diagnostics(turn)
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
    to: str = "codex",
    target_conv_id: str | None = None,
    review: list[str] | None = None,
    focus: str | None = None,
    effort: str | None = None,
    model: str | None = None,
    timeout_sec: int | None = None,
    background: bool = False,
    files: list[str] | None = None,
    baseline_dir: str | Path | None = None,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Run a zero-context read-only code review over repo or worktree diff."""
    harness_name = to.strip().lower()
    cfg = run_defaults(load_settings(store.repo_root), "review", harness_name)
    eff_effort = effort if effort is not None else cfg.effort
    eff_model = model if model is not None else cfg.model
    eff_timeout = timeout_sec if timeout_sec is not None else cfg.timeout_sec

    review_root = store.repo_root
    base_sha = None
    target_conv = None
    if target_conv_id:
        target_conv = store.get_conversation(target_conv_id)
        review_root = Path(target_conv.worktree_path or target_conv.cwd)
        base_sha = _comparison_base(target_conv)

    review_key = target_conv_id or f"{review_root}:HEAD"
    store.init_workspace()
    if review:
        targets, paths = [], []
        for entry in dict.fromkeys(review):
            try:
                targets.append(store.get_conversation(entry))
            except KeyError:
                paths.append(entry)
        if len(targets) == 1 and not paths:
            target = targets[0]
            review_root = Path(target.worktree_path or target.cwd)
            base_sha = _comparison_base(target)
            review_key = target.conv_id
            diff_stat, diff_excerpt = _review_target_diff(target)
        else:
            review_key = json.dumps([str(review_root), sorted(conv.conv_id for conv in targets), sorted(paths)])
            sections = [(conv.conv_id, *_review_target_diff(conv)) for conv in targets]
            if paths:
                sections.append(("Repository files", *review_files(review_root, paths, None)))
            diff_stat = "\n\n".join(f"{label}\n{stat}" for label, stat, _ in sections if stat)
            diff_excerpt = "\n\n".join(f"{label}\n{diff}" for label, _, diff in sections if diff)
    elif files is not None:
        if not files:
            raise ValueError("files must contain at least one review path.")
        baseline = (store.repo_root / baseline_dir).resolve() if baseline_dir is not None else None
        if baseline is not None and not baseline.is_dir():
            raise ValueError(f"Review baseline directory does not exist: {baseline}")
        diff_stat, diff_excerpt = review_files(review_root, files, baseline)
        scope = json.dumps([sorted(set(files)), str(baseline) if baseline is not None else None])
        review_key = f"{review_key}:{scope}"
    else:
        if baseline_dir is not None:
            raise ValueError("baseline_dir requires files.")
        diff_stat, diff_excerpt = (
            _review_target_diff(target_conv) if target_conv else capture_git_diff(review_root)
        )
    diff_stat = _diff_excerpt(diff_stat)
    diff_excerpt = _diff_excerpt(diff_excerpt, limit=64_000)
    conv_id = f"rev_{uuid.uuid4().hex[:8]}"
    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=conv_id,
        harness=harness_name,
        mode="review",
        cwd=str((store.scratch_ctx_dir / conv_id).resolve() if cfg.clean_context else review_root),
        clean_context=cfg.clean_context,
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
    review_context = f"Review only the supplied changes and files:\n{diff_stat}\n\n{diff_excerpt}"
    prompt = (
        "You are an independent read-only code reviewer with zero prior conversation context.\n"
        "Severity calibration:\n"
        "- Return PASS unless there is a concrete bug, logic regression, security/data-loss risk, or broken test/contract.\n"
        "- Do NOT reject for style nits, theoretical edge cases unlikely in practice, or unrequested refactors.\n"
        "- Line 1 of your reply MUST be exactly PASS or REVISE, followed by concise bullet points with file/line evidence.\n"
        f"{focus_block}\n"
        f"{review_context}"
    )

    run_id = f"review_{conv_id}"
    conv.original_prompt = prompt
    return _run_conversation(
        store, conv, prompt, background=background, run_id=run_id,
        sandbox="read-only", mode="review", adapter_override=adapter_override,
    )


def _review_target_diff(conv: ConversationRecord) -> tuple[str, str]:
    cwd = Path(conv.worktree_path or conv.cwd)
    ignored_outputs = ignored_existing_paths(cwd, conv.block_paths)
    return capture_git_diff(cwd, _comparison_base(conv) or "HEAD", ignored_outputs=ignored_outputs)


def get_worktree_diff(store: TrioStore, conv_id: str) -> tuple[ConversationRecord, str, str]:
    conv = store.get_conversation(conv_id)
    target = Path(conv.worktree_path or conv.cwd)
    if not target.exists() or (not conv.worktree_path and (conv.write_set is not None or conv.write_mode == "blocks")):
        return conv, conv.diff_stat, conv.diff_excerpt
    ignored_outputs = ignored_existing_paths(target, conv.block_paths)
    stat, excerpt = capture_git_diff(target, _comparison_base(conv), ignored_outputs=ignored_outputs)
    return conv, stat, excerpt


def apply_worktree(
    store: TrioStore, conv_id: str, *, allow_outside: bool = False,
    include_ignored: list[str] | None = None, overwrite_ignored: bool = False,
) -> dict[str, Any]:
    with store.write_transaction():
        return _apply_worktree(
            store, conv_id, allow_outside=allow_outside,
            include_ignored=include_ignored, overwrite_ignored=overwrite_ignored,
        )


def _apply_worktree(
    store: TrioStore, conv_id: str, *, allow_outside: bool,
    include_ignored: list[str] | None, overwrite_ignored: bool,
) -> dict[str, Any]:
    conv = refresh_worker_status(store, store.get_conversation(conv_id))
    if conv.mode != "dispatch" or not conv.worktree_path:
        raise ValueError(f"Conversation {conv_id} has no worker worktree.")
    target = Path(conv.worktree_path)
    if conv.cleaned or not target.is_dir():
        raise RuntimeError(f"Worktree for {conv_id} no longer exists or has been cleaned up.")
    for active in store.active_runs_at(conv.worktree_path):
        if refresh_worker_status(store, active).status in IN_PROGRESS:
            raise RuntimeError(f"Conversation {active.conv_id} is still running in this worktree.")
    if conv.status in IN_PROGRESS:
        raise RuntimeError(f"Worker {conv_id} is still running.")
    if conv.accept_cmd and conv.acceptance is None:
        raise RuntimeError(f"Host acceptance for {conv_id} has no confirmed completion.")
    warnings = {"warnings": [conv.error]} if conv.error_code == ACCEPTANCE_FAILED and conv.error else {}
    ignored_outputs = ignored_existing_paths(target, conv.block_paths)
    selected = matching_ignored_paths(target, validate_write_set(include_ignored) or [])
    selected_set = set(selected)
    base = _comparison_base(conv)
    patch, paths = worker_patch(target, base, ignored_outputs=[path for path in ignored_outputs if path not in selected_set])
    source = git_root(store.repo_root)
    forbidden = sorted(set(forbidden_write_paths(target, paths)) | set(forbidden_write_paths(source, paths)))
    if forbidden:
        return {
            "ok": False, "conv_id": conv_id, "files_touched": [],
            "error_code": "permission_denied", "error": "Worker patch contains reserved or unsafe paths.",
            "write_set_violations": forbidden, **warnings,
        }
    violations = outside_write_set(target, paths, conv.write_set)
    if violations and not allow_outside:
        return {
            "ok": False, "conv_id": conv_id, "files_touched": [],
            "error_code": "permission_denied", "error": "Worker changed files outside write_set.",
            "write_set_violations": violations, "hint": "Use trio apply --allow-outside to apply these paths.", **warnings,
        }
    patch_hash = hashlib.sha256(patch).hexdigest()
    if selected_set.intersection(ignored_outputs):
        full_patch, _ = worker_patch(target, base, ignored_outputs=ignored_outputs)
        patch_hash = hashlib.sha256(full_patch).hexdigest()
    try:
        touched = apply_worker_patch(source, patch, paths)
    except (OSError, RuntimeError, ValueError) as exc:
        return {
            "ok": False, "conv_id": conv_id, "files_touched": [],
            "error_code": "operation_failed", "error": str(exc), "write_set_violations": violations, **warnings,
        }
    report = {}
    if include_ignored is not None:
        report, copy_violations = _deliver_ignored_files(target, source, conv, selected, allow_outside, overwrite_ignored)
        violations = sorted(set(violations) | copy_violations)
    if not conv.pending_ignored_paths:
        conv.applied_at = utc_now_iso()
        conv.applied_patch_hash = patch_hash
    store.save_conversation(conv)
    if conv.pending_ignored_paths:
        hint = "Preserve the remaining ignored outputs before cleaning up the worktree."
    else:
        hint = "Reclaim the worktree with trio gc --apply or trio cleanup --force."
    refused = report.get("refused_total", 0)
    return {
        "ok": not refused, "conv_id": conv_id, "files_touched": touched,
        "write_set_violations": violations[:IGNORED_REPORT_LIMIT] if include_ignored is not None else violations,
        **({"write_set_violations_total": len(violations)}
           if include_ignored is not None and len(violations) > IGNORED_REPORT_LIMIT else {}),
        **({"ignored": report} if include_ignored is not None else {}),
        **({"error_code": "ignored_files_refused", "error": f"Refused to copy {refused} ignored file(s)."} if refused else {}),
        "applied_at": conv.applied_at,
        "hint": hint,
        **warnings,
    }


def _deliver_ignored_files(
    target: Path, source: Path, conv: ConversationRecord, paths: list[str], allow_outside: bool, overwrite: bool,
) -> tuple[dict, set[str]]:
    forbidden = set(forbidden_write_paths(target, paths)) | set(forbidden_write_paths(source, paths))
    outside = set(outside_write_set(target, paths, conv.write_set)) - forbidden
    results = {"refused": [], "copied": [], "skipped_identical": []}
    pending = set(conv.pending_ignored_paths)
    for path in paths:
        try:
            if path in forbidden:
                raise ValueError("Path is reserved or unsafe.")
            if path in outside and not allow_outside:
                raise ValueError("Path is outside write_set. Use allow_outside=True to copy it.")
            copied = copy_ignored_file(target, source, path, overwrite=overwrite)
        except (OSError, RuntimeError, ValueError) as exc:
            results["refused"].append({"path": path, "reason": str(exc)})
            pending.add(path)
        else:
            results["copied" if copied else "skipped_identical"].append(path)
            pending.discard(path)
    conv.pending_ignored_paths = sorted(pending)
    remaining = IGNORED_REPORT_LIMIT
    report = {}
    for name, items in results.items():
        report[name] = items[:remaining]
        report[f"{name}_total"] = len(items)
        remaining -= len(report[name])
    return report, outside


def worktree_unapplied_changes(
    store: TrioStore, conv: ConversationRecord, wt_path: Path | None, branch_ref: str | None,
) -> tuple[list[str], int]:
    dirty_files: list[str] = []
    refs: list[str] = []
    if wt_path and wt_path.is_dir():
        entries = git_paths(wt_path, "status", "--porcelain", "--no-renames", "--untracked-files=all", "--", *CACHE_PATHSPECS)
        dirty_files.extend(entry[3:] for entry in entries)
        dirty_files.extend(ignored_existing_paths(wt_path, conv.block_paths))
        dirty_files.extend(path for path in conv.pending_ignored_paths if (wt_path / path).exists() and path not in dirty_files)
        refs.append(_git(wt_path, "rev-parse", "HEAD").stdout.strip())
    if branch_ref:
        refs.append(branch_ref)
    if not refs:
        return dirty_files, 0
    base_ref = _comparison_base(conv)
    main_head = _git(store.repo_root, "rev-parse", "--verify", "HEAD", check=False).stdout.strip()
    not_refs = [ref for ref in (base_ref, main_head) if ref]
    ahead_commits = int(_git(
        store.repo_root, "rev-list", "--count", "--full-history", *refs, "--not", *not_refs, "--", *CACHE_PATHSPECS,
    ).stdout)
    return dirty_files, ahead_commits


def cleanup_worktree(
    store: TrioStore, conv_id: str, *, delete_branch: bool = True, force: bool = False, preserve_age: bool = False,
) -> dict[str, Any]:
    """Remove an isolated git worktree and optionally delete its temporary branch."""
    with store.write_transaction():
        return _cleanup_worktree(store, conv_id, delete_branch=delete_branch, force=force, preserve_age=preserve_age)


def _cleanup_worktree(
    store: TrioStore, conv_id: str, *, delete_branch: bool, force: bool, preserve_age: bool,
) -> dict[str, Any]:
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
        dirty_files, ahead_commits = worktree_unapplied_changes(store, conv, wt_path, branch_ref if branch_exists else None)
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
            if proc.returncode and not force and wt_path.is_dir():
                entries = git_paths(wt_path, "status", "--porcelain", "--no-renames", "--untracked-files=all")
                if entries and all(is_cache_artifact(entry[3:]) for entry in entries):
                    proc = _git(store.repo_root, "worktree", "remove", "--force", str(wt_path), check=False)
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
        if not preserve_age:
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
