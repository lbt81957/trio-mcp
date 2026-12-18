"""High-level ask, dispatch, review, and session continuation."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from trio_mcp.acceptance import ACCEPTANCE_FAILED as ACCEPTANCE_FAILED, acceptance_args
from trio_mcp.adapters import TurnResult
from trio_mcp.config import (
    Peer, allow_write_default, load_settings, resolve_route, run_defaults, setting_section, validate_peer_model,
)
from trio_mcp.delivery import (
    apply_worktree as apply_worktree, cleanup_worktree as cleanup_worktree,
    check_in_place_retry, check_write_dispatch, has_clean_diff, prepare_dispatch_worktree,
    resolve_extra_read_dirs, worktree_changes,
)
from trio_mcp.review import prepare_review
from trio_mcp.runner import (
    job_stem, sandbox_for, is_pid_alive, refresh_worker_status, run_conversation,
)
from trio_mcp.store import IN_PROGRESS, ConversationRecord, TrioStore, reject_legacy_blocks, utc_now_iso
from trio_mcp.workspace import forbidden_write_paths, git_root, review_files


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
    peer: Peer | None = None,
    role: str | None = None,
    targets: str | list[str] | None = None,
    to: str | None = None,
    effort: str | None = None,
    model: str | None = None,
    timeout_sec: int | None = None,
    background: bool = False,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Consult another AI harness read-only."""
    if role is not None and to is not None:
        raise ValueError("Choose a role or a physical harness.")
    cfg = resolve_route(load_settings(store.repo_root), role or "technical", "ask", peer=peer, to=to)
    validate_peer_model(peer, model)
    paths = [targets] if isinstance(targets, str) else targets
    if paths:
        _, context = review_files(store.repo_root, list(dict.fromkeys(paths)), None, limit=64_000)
        prompt += f"\n\nRepository files supplied by the host:\n{context}"

    conv_id = f"conv_{uuid.uuid4().hex[:8]}"
    run_id = f"ask_{conv_id}"

    store.init_workspace()

    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=conv_id,
        peer=peer,
        role=cfg.role,
        harness=cfg.harness,
        mode="ask",
        cwd=str(store.repo_root),
        effort=effort if effort is not None else cfg.effort,
        model=model if model is not None else cfg.model,
        timeout_sec=timeout_sec if timeout_sec is not None else cfg.timeout_sec,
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
    peer: Peer | None = None,
    to: str | None = None,
    design_doc: str | None = None,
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
    if snapshot not in {"head", "working"} or (snapshot == "working" and not use_worktree):
        raise ValueError("snapshot must be 'head' or 'working', and 'working' requires a worktree.")
    settings = load_settings(store.repo_root)
    if design_doc is not None:
        if not use_worktree:
            raise ValueError("design_doc requires worktree=True.")
        if to is not None or extra_read_dirs:
            raise ValueError("design_doc uses the configured design role without extra directories.")
        if forbidden_write_paths(store.repo_root, [design_doc]) or (store.repo_root / design_doc).is_dir():
            raise ValueError(f"Unsafe design_doc path. Expected a repository-relative file: {design_doc!r}")
        allow_unsandboxed_write = False
        extra_read_dirs = []
    role = "design" if design_doc is not None else "implementation"
    cfg = resolve_route(settings, role, "dispatch", peer=peer, to=to)
    validate_peer_model(peer, model)
    harness_name = cfg.harness
    dispatch = setting_section(settings, "dispatch")
    options = dispatch | setting_section(dispatch, harness_name)
    if extra_read_dirs is None:
        extra_read_dirs = options.get("extra_read_dirs", [])
    if not isinstance(extra_read_dirs, list) or any(not isinstance(path, str) for path in extra_read_dirs):
        raise ValueError("extra_read_dirs must be a list of directory paths.")
    if allow_unsandboxed_write is None:
        allow_unsandboxed_write = allow_write_default(settings, harness_name)
    warnings = [] if design_doc is not None else check_write_dispatch(harness_name, allow_unsandboxed_write)
    if accept_cmd is None:
        accept_cmd = setting_section(settings, "acceptance").get("cmd")
    if accept_cmd is not None and not acceptance_args(accept_cmd):
        accept_cmd = None

    conv_id = f"wrk_{uuid.uuid4().hex[:8]}"
    run_id = f"dispatch_{conv_id}"
    read_dirs = []
    if extra_read_dirs:
        if harness_name != "claude":
            raise ValueError("extra_read_dirs is supported for direct Claude dispatch.")
        worker_dir = (store.worktrees_dir / conv_id).resolve() if use_worktree else store.repo_root
        read_dirs = resolve_extra_read_dirs(extra_read_dirs, worker_dir)

    store.init_workspace()
    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=conv_id,
        peer=peer,
        harness=harness_name,
        role=cfg.role,
        design_doc=design_doc,
        mode="dispatch",
        cwd=str(store.repo_root),
        snapshot=snapshot if use_worktree else None,
        extra_read_dirs=read_dirs,
        warnings=warnings,
        accept_cmd=accept_cmd,
        effort=effort if effort is not None else cfg.effort,
        model=model if model is not None else cfg.model,
        timeout_sec=timeout_sec if timeout_sec is not None else cfg.timeout_sec,
        run_id=run_id,
        original_prompt=prompt,
        allow_unsandboxed_write=bool(allow_unsandboxed_write),
        created_at=now,
        updated_at=now,
    )
    if use_worktree and not background:
        prepare_dispatch_worktree(store, conv)
    return _run_conversation(
        store, conv, prompt, background=background, run_id=run_id,
        sandbox=sandbox_for(conv), mode="dispatch", adapter_override=adapter_override,
    )


def _check_worktree_retry(
    store: TrioStore, original: ConversationRecord, worktree_path: str, *, refresh_active: bool = True,
) -> None:
    if not has_clean_diff(original):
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
    if worktree_changes(cwd, base):
        raise ValueError(f"Cannot retry {original.conv_id} because its worktree has changes relative to its saved base.")


def _retry_inputs(
    store: TrioStore, original: ConversationRecord, *, refresh_active: bool = True,
) -> tuple[str, list[str]]:
    reject_legacy_blocks(original)
    warnings = _check_continuation(store, original)
    conv_id = original.conv_id
    empty_done = original.status == "done" and not original.last_response.strip()
    if original.mode == "dispatch" and not original.worktree_path:
        check_in_place_retry(original)
    if original.status not in {"failed", "timeout"} and not empty_done:
        raise ValueError(f"Conversation {conv_id} must be failed, timed out, or completed without output to retry.")
    fresh_scratch = original.mode in {"ask", "review"} and Path(original.cwd).parent == store.scratch_ctx_dir
    if original.cleaned or (not fresh_scratch and not Path(original.cwd).is_dir()):
        raise RuntimeError(f"Working directory for {conv_id} no longer exists or has been cleaned up: {original.cwd}")
    if original.mode == "dispatch" and original.worktree_path:
        _check_worktree_retry(store, original, original.worktree_path, refresh_active=refresh_active)
    prompt = original.original_prompt
    if prompt is None:
        # Older detached runs kept the original prompt only in the job payload.
        original_run = f"{original.mode}_{conv_id}"
        job_file = store.logs_dir / f"{job_stem(original, original_run)}.job.json"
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
    fresh_scratch = original.mode in {"ask", "review"} and Path(original.cwd).parent == store.scratch_ctx_dir

    if original.snapshot_skipped_paths:
        warnings.append(f"Working snapshot skipped untracked files: {', '.join(original.snapshot_skipped_paths)}")
    prefix = {"ask": "conv", "dispatch": "wrk", "review": "rev"}[original.mode]
    new_id = f"{prefix}_{uuid.uuid4().hex[:8]}"
    retry_cwd = original.cwd
    if fresh_scratch:
        retry_cwd = str(store.repo_root)
    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=new_id, harness=original.harness, mode=original.mode, role=original.role, peer=original.peer,
        design_doc=original.design_doc,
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
        sandbox=sandbox_for(conv),
        mode=conv.mode, adapter_override=adapter_override,
    )


def _check_continuation(store: TrioStore, conv: ConversationRecord) -> list[str]:
    # Recheck current permissions against the saved client, even if the
    # default client changed after this session was created.
    settings = load_settings(store.repo_root)
    if conv.role:
        resolve_route(settings, conv.role, conv.mode, peer=conv.peer)
    if sandbox_for(conv) == "workspace-write":
        return check_write_dispatch(conv.harness, allow_write_default(settings, conv.harness))
    return []


def reply_eligible(store: TrioStore, conv: ConversationRecord) -> bool:
    """Check the saved session and current reply policy without touching worker state."""
    if not conv.resumable:
        return False
    try:
        _check_continuation(store, conv)
    except (OSError, RuntimeError, ValueError):
        return False
    return True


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
    _check_continuation(store, conv)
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

    sandbox = sandbox_for(conv)
    if effort is not None:
        conv.effort = effort
    if model is not None:
        validate_peer_model(conv.peer, model)
        conv.model = model
    if timeout_sec is not None:
        conv.timeout_sec = timeout_sec
    if conv.timeout_sec is None:
        conv.timeout_sec = run_defaults(load_settings(store.repo_root), conv.mode, conv.harness).timeout_sec
    run_id = f"reply_{conv_id}_t{conv.turn_count + 1}"

    return _run_conversation(
        store, conv, message, background=background, run_id=run_id, sandbox=sandbox,
        mode="reply", session_id=conv.remote_session_id, adapter_override=adapter_override,
    )


def review_diff(
    store: TrioStore, *, peer: Peer | None = None, to: str | None = None, target_conv_id: str | None = None,
    review: list[str] | None = None, focus: str | None = None,
    effort: str | None = None, model: str | None = None, timeout_sec: int | None = None,
    background: bool = False, files: list[str] | None = None,
    baseline_dir: str | Path | None = None, adapter_override: Any | None = None,
) -> RelayOutcome:
    conv, prompt = prepare_review(
        store, peer=peer, to=to, target_conv_id=target_conv_id, review=review, focus=focus,
        effort=effort, model=model, timeout_sec=timeout_sec, files=files, baseline_dir=baseline_dir,
    )
    if prompt is None:
        store.write_response(conv)
        store.save_conversation(conv)
        return RelayOutcome(conversation=conv, verdict=conv.verdict)
    return _run_conversation(
        store, conv, prompt, background=background, run_id=f"review_{conv.conv_id}",
        sandbox="read-only", mode="review", adapter_override=adapter_override,
    )
