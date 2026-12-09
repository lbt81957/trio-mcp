"""High-level ask, dispatch, review, and session continuation."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from trio_mcp import delivery
from trio_mcp.acceptance import ACCEPTANCE_FAILED as ACCEPTANCE_FAILED, acceptance_args
from trio_mcp.adapters import TurnResult
from trio_mcp.config import allow_write_default, load_settings, run_defaults, setting_section
from trio_mcp.delivery import (
    _check_in_place_retry, _check_write_dispatch, _has_clean_diff, _prepare_dispatch_worktree,
    _resolve_extra_read_dirs, _worktree_changes,
)
from trio_mcp.review import prepare_review
from trio_mcp.runner import (
    _job_stem, _sandbox_for, is_pid_alive, refresh_worker_status, run_conversation,
)
from trio_mcp.store import IN_PROGRESS, ConversationRecord, TrioStore, reject_legacy_blocks, utc_now_iso
from trio_mcp.workspace import git_root


class RelayOutcome(BaseModel):
    conversation: ConversationRecord
    turn: TurnResult | None = None
    diff_stat: str = ""
    diff_excerpt: str = ""
    verdict: str | None = None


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
    conv, turn = run_conversation(
        store, conv, prompt, background=background, run_id=run_id, sandbox=sandbox,
        mode=mode, session_id=session_id, adapter_override=adapter_override,
    )
    return RelayOutcome(
        conversation=conv, turn=turn, diff_stat=conv.diff_stat, diff_excerpt=conv.diff_excerpt, verdict=conv.verdict,
    )


def ask_peer(
    store: TrioStore,
    *,
    prompt: str,
    to: str = "codex",
    effort: str | None = None,
    model: str | None = None,
    timeout_sec: int | None = None,
    background: bool = False,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Consult another AI harness read-only."""
    harness_name = to.strip().lower()
    cfg = run_defaults(load_settings(store.repo_root), "ask", harness_name)
    eff_effort = effort if effort is not None else cfg.effort
    eff_model = model if model is not None else cfg.model
    eff_timeout = timeout_sec if timeout_sec is not None else cfg.timeout_sec

    conv_id = f"conv_{uuid.uuid4().hex[:8]}"
    run_id = f"ask_{conv_id}"

    store.init_workspace()
    target_cwd = store.repo_root
    if harness_name == "agy":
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
        run_id=run_id,
        original_prompt=prompt,
        created_at=now,
        updated_at=now,
    )
    return _run_conversation(
        store, conv, prompt, background=background, run_id=run_id,
        sandbox="read-only", mode="ask", adapter_override=adapter_override,
    )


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
    if extra_read_dirs is None:
        extra_read_dirs = options.get("extra_read_dirs", [])
    if not isinstance(extra_read_dirs, list) or any(not isinstance(path, str) for path in extra_read_dirs):
        raise ValueError("extra_read_dirs must be a list of directory paths.")
    if allow_unsandboxed_write is None:
        allow_unsandboxed_write = allow_write_default(settings, harness_name)
    warnings = _check_write_dispatch(harness_name, allow_unsandboxed_write)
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
        if harness_name != "claude":
            raise ValueError("extra_read_dirs is supported for direct Claude dispatch.")
        worker_dir = (store.worktrees_dir / conv_id).resolve() if use_worktree else store.repo_root
        read_dirs = _resolve_extra_read_dirs(extra_read_dirs, worker_dir)

    store.init_workspace()
    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=conv_id,
        harness=harness_name,
        mode="dispatch",
        cwd=str(store.repo_root),
        snapshot=snapshot if use_worktree else None,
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
    if use_worktree and not background:
        with store.write_transaction():
            _prepare_dispatch_worktree(store, conv)
    return _run_conversation(
        store, conv, prompt, background=background, run_id=run_id,
        sandbox=_sandbox_for(conv), mode="dispatch", adapter_override=adapter_override,
    )


def _check_worktree_retry(
    store: TrioStore, original: ConversationRecord, worktree_path: str, *, refresh_active: bool = True,
) -> None:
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
        if refresh_active:
            active = refresh_worker_status(store, active)
        if active.status in IN_PROGRESS and (active.pid is None or is_pid_alive(active.pid)):
            raise RuntimeError(f"Conversation {active.conv_id} is still running in this worktree.")
    if _worktree_changes(cwd, base):
        raise ValueError(f"Cannot retry {original.conv_id} because its worktree has changes relative to its saved base.")


def _retry_inputs(
    store: TrioStore, original: ConversationRecord, *, refresh_active: bool = True,
) -> tuple[str, list[str]]:
    reject_legacy_blocks(original)
    conv_id = original.conv_id
    empty_done = original.status == "done" and not original.last_response.strip()
    if original.mode == "dispatch" and not original.worktree_path:
        _check_in_place_retry(original)
    if original.status not in {"failed", "timeout"} and not empty_done:
        raise ValueError(f"Conversation {conv_id} must be failed, timed out, or completed without output to retry.")
    fresh_scratch = original.mode in {"ask", "review"} and original.harness == "agy"
    if original.cleaned or (not fresh_scratch and not Path(original.cwd).is_dir()):
        raise RuntimeError(f"Working directory for {conv_id} no longer exists or has been cleaned up: {original.cwd}")
    if original.mode == "dispatch" and original.worktree_path:
        _check_worktree_retry(store, original, original.worktree_path, refresh_active=refresh_active)
    warnings = []
    if _sandbox_for(original) == "workspace-write":
        allowed = original.allow_unsandboxed_write or allow_write_default(load_settings(store.repo_root), original.harness)
        warnings.extend(_check_write_dispatch(original.harness, allowed))

    prompt = original.original_prompt
    if prompt is None:
        # Older detached runs kept the original prompt only in the job payload.
        original_run = f"{original.mode}_{conv_id}"
        job_file = store.logs_dir / f"{_job_stem(original, original_run)}.job.json"
        try:
            payload = json.loads(job_file.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                prompt = payload.get("prompt")
        except (OSError, ValueError):
            pass
    if not isinstance(prompt, str):
        raise ValueError(f"Conversation {conv_id} has no saved original prompt. Submit it again as a new request.")
    return prompt, warnings


def retry_eligible(store: TrioStore, conv: ConversationRecord) -> bool:
    """Check the retry contract without refreshing or modifying stored state."""
    try:
        _retry_inputs(store, conv, refresh_active=False)
    except (OSError, RuntimeError, ValueError, KeyError):
        return False
    return True


def retry_peer(
    store: TrioStore,
    *,
    conv_id: str,
    timeout_sec: int | None = None,
    background: bool = True,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Replay the first prompt in a new session."""
    original = store.get_conversation(conv_id)
    reject_legacy_blocks(original)
    original = refresh_worker_status(store, original)
    prompt, warnings = _retry_inputs(store, original)
    fresh_scratch = original.mode in {"ask", "review"} and original.harness == "agy"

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
        base_sha=original.base_sha, effort=original.effort,
        model=original.model, timeout_sec=timeout_sec if timeout_sec is not None else original.timeout_sec,
        diff_stat=original.diff_stat if original.mode == "review" else "",
        diff_excerpt=original.diff_excerpt if original.mode == "review" else "",
        original_prompt=prompt, retry_of=conv_id,
        allow_unsandboxed_write=original.allow_unsandboxed_write, created_at=now, updated_at=now,
        snapshot=original.snapshot, snapshot_sha=original.snapshot_sha, snapshot_overlay_hash=original.snapshot_overlay_hash,
        snapshot_skipped_paths=original.snapshot_skipped_paths,
        accept_cmd=original.accept_cmd,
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
    conv = store.get_conversation(conv_id)
    reject_legacy_blocks(conv)
    conv = refresh_worker_status(store, conv)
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


def review_diff(
    store: TrioStore, *, to: str = "codex", target_conv_id: str | None = None,
    review: list[str] | None = None, focus: str | None = None,
    effort: str | None = None, model: str | None = None, timeout_sec: int | None = None,
    background: bool = False, files: list[str] | None = None,
    baseline_dir: str | Path | None = None, adapter_override: Any | None = None,
) -> RelayOutcome:
    conv, prompt = prepare_review(
        store, to=to, target_conv_id=target_conv_id, review=review, focus=focus,
        effort=effort, model=model, timeout_sec=timeout_sec, files=files, baseline_dir=baseline_dir,
    )
    if prompt is None:
        conv.harness = adapter_override.name if adapter_override else conv.harness
        store.write_response(conv)
        store.save_conversation(conv)
        return RelayOutcome(conversation=conv, verdict=conv.verdict)
    return _run_conversation(
        store, conv, prompt, background=background, run_id=f"review_{conv.conv_id}",
        sandbox="read-only", mode="review", adapter_override=adapter_override,
    )


def _refresh_worktree_runs(store: TrioStore, conv_id: str) -> None:
    conv = refresh_worker_status(store, store.get_conversation(conv_id))
    if conv.worktree_path:
        for active in store.active_runs_at(conv.worktree_path):
            refresh_worker_status(store, active)


def apply_worktree(
    store: TrioStore, conv_id: str, *, include_ignored: list[str] | None = None, overwrite_ignored: bool = False,
) -> dict[str, Any]:
    with store.write_transaction():
        _refresh_worktree_runs(store, conv_id)
        return delivery.apply_worktree(store, conv_id, include_ignored=include_ignored, overwrite_ignored=overwrite_ignored)


def cleanup_worktree(
    store: TrioStore, conv_id: str, *, delete_branch: bool = True, force: bool = False, preserve_age: bool = False,
) -> dict[str, Any]:
    with store.write_transaction():
        _refresh_worktree_runs(store, conv_id)
        return delivery.cleanup_worktree(store, conv_id, delete_branch=delete_branch, force=force, preserve_age=preserve_age)
