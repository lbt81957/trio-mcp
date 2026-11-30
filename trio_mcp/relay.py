"""Core three-harness relay: lossless ask/reply, sandboxed worktree dispatch, and calibrated review."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from trio_mcp.adapters import AgyAdapter, ClaudeAdapter, CodexAdapter, TurnResult
from trio_mcp.config import resolve_target
from trio_mcp.store import ConversationRecord, TrioStore, utc_now_iso


class RelayOutcome(BaseModel):
    conversation: ConversationRecord
    turn: TurnResult | None = None
    diff_stat: str = ""
    diff_excerpt: str = ""
    verdict: str | None = None
    revise_count: int = 0
    escalation_advisory: str | None = None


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


def capture_git_diff(work_dir: Path) -> tuple[str, str]:
    """Return (diff_stat, diff_excerpt) for uncommitted changes + untracked text files."""
    status_proc = subprocess.run(
        ["git", "-C", str(work_dir), "status", "--short"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    stat_proc = subprocess.run(
        ["git", "-C", str(work_dir), "diff", "--stat", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    diff_proc = subprocess.run(
        ["git", "-C", str(work_dir), "diff", "--no-color", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    stat_parts = [p for p in (status_proc.stdout.strip(), stat_proc.stdout.strip()) if p]
    diff_text = diff_proc.stdout
    for line in status_proc.stdout.splitlines():
        if line.startswith("?? "):
            rel = line[3:].strip().strip('"')
            target = work_dir / rel
            if target.is_file():
                preview = target.read_text(encoding="utf-8", errors="replace")[:2500]
                diff_text += f"\n--- /dev/null\n+++ b/{rel}\n{preview}\n"
    return "\n".join(stat_parts), diff_text[:16000]


def _create_isolated_worktree(store: TrioStore, conv_id: str) -> tuple[Path, str]:
    worktree_dir = (store.worktrees_dir / conv_id).resolve()
    branch_name = f"trio/{conv_id}"
    worktree_dir.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "-C", str(store.repo_root), "worktree", "add", "-b", branch_name, str(worktree_dir), "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to create git worktree at {worktree_dir}: {proc.stderr.strip()}")
    return worktree_dir, branch_name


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
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Consult another AI harness read-only (default: strategist -> agy with zero codebase context)."""
    harness_name, norm_role, cfg = resolve_target(to, role, store.repo_root)
    adapter = adapter_override or get_adapter(harness_name)

    use_clean = cfg.clean_context if clean_context is None else clean_context
    eff_effort = effort if effort is not None else (cfg.effort or "high")
    eff_model = model if model is not None else cfg.model
    eff_timeout = timeout_sec if timeout_sec is not None else cfg.timeout_sec

    conv_id = f"conv_{uuid.uuid4().hex[:8]}"
    run_id = f"ask_{conv_id}"

    target_cwd = store.repo_root
    if use_clean:
        target_cwd = (store.scratch_ctx_dir / conv_id).resolve()
        target_cwd.mkdir(parents=True, exist_ok=True)

    turn = adapter.run_turn(
        prompt=prompt,
        cwd=target_cwd,
        sandbox="read-only",
        session_id=None,
        model=eff_model,
        effort=eff_effort,
        logs_dir=store.logs_dir,
        run_id=run_id,
        timeout_sec=eff_timeout,
    )
    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=conv_id,
        harness=adapter.name,
        role=norm_role,
        mode="ask",
        remote_session_id=turn.session_id,
        cwd=str(target_cwd),
        clean_context=use_clean,
        turn_count=1,
        status="active" if turn.ok else "failed",
        last_summary=(turn.response_text or turn.raw_error or "")[:300],
        last_response=turn.response_text,
        error=turn.raw_error,
        created_at=now,
        updated_at=now,
    )
    store.save_conversation(conv)
    return RelayOutcome(conversation=conv, turn=turn)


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
    if os.name == "nt" and harness_name != "codex" and not allow_unsandboxed_write:
        raise PermissionError(
            f"Write dispatch to '{harness_name}' on native Windows lacks an OS write sandbox. "
            "Use role='coder' / to='codex' (verified workspace-write sandbox) or pass allow_unsandboxed_write=True explicitly."
        )

    eff_worktree = True if use_worktree is None else use_worktree
    eff_effort = effort if effort is not None else (cfg.effort or "xhigh")
    eff_model = model if model is not None else cfg.model
    eff_timeout = timeout_sec if timeout_sec is not None else cfg.timeout_sec

    conv_id = f"wrk_{uuid.uuid4().hex[:8]}"
    run_id = f"dispatch_{conv_id}"

    worktree_path: Path | None = None
    branch_name: str | None = None
    target_cwd = store.repo_root
    if eff_worktree:
        worktree_path, branch_name = _create_isolated_worktree(store, conv_id)
        target_cwd = worktree_path

    now = utc_now_iso()
    if background:
        store.init_workspace()
        job_file = store.logs_dir / f"{conv_id}.job.json"
        job_payload = {
            "harness": harness_name,
            "prompt": prompt,
            "cwd": str(target_cwd),
            "worktree_path": str(worktree_path) if worktree_path else None,
            "model": eff_model,
            "effort": eff_effort,
            "timeout_sec": eff_timeout,
            "run_id": run_id,
        }
        job_file.write_text(json.dumps(job_payload, ensure_ascii=False), encoding="utf-8")

        conv = ConversationRecord(
            conv_id=conv_id,
            harness=harness_name,
            role=norm_role,
            mode="dispatch",
            cwd=str(target_cwd),
            worktree_path=str(worktree_path) if worktree_path else None,
            branch_name=branch_name,
            turn_count=1,
            status="running",
            last_summary=f"Running in background ({harness_name}, effort={eff_effort})...",
            created_at=now,
            updated_at=now,
        )
        store.save_conversation(conv)

        popen_kwargs: dict[str, Any] = {
            "cwd": str(store.repo_root),
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            )
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(
            [sys.executable, "-m", "trio_mcp.worker", str(store.repo_root), conv_id, str(job_file)],
            **popen_kwargs,
        )
        conv.pid = proc.pid
        conv.updated_at = utc_now_iso()
        store.save_conversation(conv)
        return RelayOutcome(conversation=conv)

    adapter = adapter_override or get_adapter(harness_name)
    turn = adapter.run_turn(
        prompt=prompt,
        cwd=target_cwd,
        sandbox="workspace-write",
        session_id=None,
        model=eff_model,
        effort=eff_effort,
        logs_dir=store.logs_dir,
        run_id=run_id,
        timeout_sec=eff_timeout,
    )
    diff_stat, diff_excerpt = capture_git_diff(target_cwd) if worktree_path else ("", "")

    conv = ConversationRecord(
        conv_id=conv_id,
        harness=adapter.name,
        role=norm_role,
        mode="dispatch",
        remote_session_id=turn.session_id,
        cwd=str(target_cwd),
        worktree_path=str(worktree_path) if worktree_path else None,
        branch_name=branch_name,
        turn_count=1,
        status="active" if turn.ok else "failed",
        last_summary=(turn.response_text or turn.raw_error or "")[:300],
        last_response=turn.response_text,
        diff_stat=diff_stat,
        diff_excerpt=diff_excerpt,
        error=turn.raw_error,
        created_at=now,
        updated_at=utc_now_iso(),
    )
    store.save_conversation(conv)
    return RelayOutcome(
        conversation=conv,
        turn=turn,
        diff_stat=diff_stat,
        diff_excerpt=diff_excerpt,
    )


def reply_peer(
    store: TrioStore,
    *,
    conv_id: str,
    message: str,
    effort: str | None = None,
    model: str | None = None,
    timeout_sec: int | None = None,
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Continue a lossless multi-turn ask or dispatch conversation."""
    conv = store.get_conversation(conv_id)
    if conv.status == "running":
        raise RuntimeError(f"Conversation {conv_id} is still running in the background; check status first.")
    if not conv.remote_session_id:
        raise RuntimeError(f"Conversation {conv_id} has no remote_session_id to resume.")

    adapter = adapter_override or get_adapter(conv.harness)
    sandbox = "workspace-write" if conv.mode == "dispatch" else "read-only"
    eff_effort = effort or ("high" if conv.mode != "ask" else "medium")
    eff_timeout = timeout_sec or (600 if conv.mode == "dispatch" else 300)
    run_id = f"reply_{conv_id}_t{conv.turn_count + 1}"
    cwd = Path(conv.cwd)

    turn = adapter.run_turn(
        prompt=message,
        cwd=cwd,
        sandbox=sandbox,
        session_id=conv.remote_session_id,
        model=model,
        effort=eff_effort,
        logs_dir=store.logs_dir,
        run_id=run_id,
        timeout_sec=eff_timeout,
    )
    diff_stat, diff_excerpt = ("", "")
    if conv.mode == "dispatch" and conv.worktree_path and Path(conv.worktree_path).exists():
        diff_stat, diff_excerpt = capture_git_diff(Path(conv.worktree_path))

    conv.turn_count += 1
    conv.remote_session_id = turn.session_id or conv.remote_session_id
    conv.status = "active" if turn.ok else "failed"
    conv.last_summary = (turn.response_text or turn.raw_error or "")[:300]
    conv.last_response = turn.response_text
    conv.diff_stat = diff_stat
    conv.diff_excerpt = diff_excerpt
    conv.error = turn.raw_error
    conv.updated_at = utc_now_iso()
    store.save_conversation(conv)

    return RelayOutcome(
        conversation=conv,
        turn=turn,
        diff_stat=diff_stat,
        diff_excerpt=diff_excerpt,
    )


def _parse_review_verdict(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip().upper()
        if not stripped:
            continue
        if stripped.startswith("PASS"):
            return "PASS"
        if stripped.startswith("REVISE"):
            return "REVISE"
        break
    return "REVISE"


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
    adapter_override: Any | None = None,
) -> RelayOutcome:
    """Run a zero-context read-only code review over repo or worktree diff."""
    harness_name, norm_role, cfg = resolve_target(to, role, store.repo_root)
    adapter = adapter_override or get_adapter(harness_name)

    eff_effort = effort if effort is not None else (cfg.effort or "high")
    eff_model = model if model is not None else cfg.model
    eff_timeout = timeout_sec if timeout_sec is not None else cfg.timeout_sec

    review_root = store.repo_root
    if target_conv_id:
        target_conv = store.get_conversation(target_conv_id)
        review_root = Path(target_conv.worktree_path or target_conv.cwd)

    diff_stat, diff_excerpt = capture_git_diff(review_root)
    conv_id = f"rev_{uuid.uuid4().hex[:8]}"
    now = utc_now_iso()

    if not diff_stat.strip() and not diff_excerpt.strip():
        conv = ConversationRecord(
            conv_id=conv_id,
            harness=adapter.name,
            role=norm_role,
            mode="review",
            cwd=str(review_root),
            status="active",
            last_summary="PASS (no changes to review)",
            last_response="PASS\nNo uncommitted or untracked changes detected.",
            created_at=now,
            updated_at=now,
        )
        store.save_conversation(conv)
        return RelayOutcome(conversation=conv, verdict="PASS", revise_count=0)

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

    turn = adapter.run_turn(
        prompt=prompt,
        cwd=review_root,
        sandbox="read-only",
        session_id=None,
        model=eff_model,
        effort=eff_effort,
        logs_dir=store.logs_dir,
        run_id=f"review_{conv_id}",
        timeout_sec=eff_timeout,
    )

    verdict = _parse_review_verdict(turn.response_text) if turn.ok else "REVISE"
    diff_hash = hashlib.sha256(f"{diff_stat}\n{diff_excerpt}".encode("utf-8")).hexdigest()
    revise_count = store.record_review_outcome(diff_hash, verdict) if turn.ok else store.get_revise_count(diff_hash)

    advisory: str | None = None
    if verdict == "REVISE" and revise_count >= 2:
        advisory = (
            f"This diff has received {revise_count} consecutive REVISE verdicts. "
            "Escalate to human judgment instead of looping automatically."
        )

    conv = ConversationRecord(
        conv_id=conv_id,
        harness=adapter.name,
        role=norm_role,
        mode="review",
        remote_session_id=turn.session_id,
        cwd=str(review_root),
        status="active" if turn.ok else "failed",
        last_summary=f"{verdict}: {(turn.response_text or turn.raw_error or '')[:260]}",
        last_response=turn.response_text,
        diff_stat=diff_stat,
        diff_excerpt=diff_excerpt,
        error=turn.raw_error,
        created_at=now,
        updated_at=utc_now_iso(),
    )
    store.save_conversation(conv)

    return RelayOutcome(
        conversation=conv,
        turn=turn,
        diff_stat=diff_stat,
        diff_excerpt=diff_excerpt,
        verdict=verdict,
        revise_count=revise_count,
        escalation_advisory=advisory,
    )


def get_worktree_diff(store: TrioStore, conv_id: str) -> tuple[ConversationRecord, str, str]:
    conv = store.get_conversation(conv_id)
    target = Path(conv.worktree_path or conv.cwd)
    if not target.exists():
        return conv, conv.diff_stat, conv.diff_excerpt
    stat, excerpt = capture_git_diff(target)
    return conv, stat, excerpt


def cleanup_worktree(store: TrioStore, conv_id: str, *, delete_branch: bool = True) -> dict[str, Any]:
    """Remove an isolated git worktree and optionally delete its temporary branch."""
    conv = store.get_conversation(conv_id)
    removed_worktree = False
    deleted_branch = False
    notes: list[str] = []

    if conv.worktree_path:
        wt_path = Path(conv.worktree_path)
        if wt_path.exists():
            proc = subprocess.run(
                ["git", "-C", str(store.repo_root), "worktree", "remove", "--force", str(wt_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if proc.returncode == 0:
                removed_worktree = True
            else:
                notes.append(proc.stderr.strip() or proc.stdout.strip())
        else:
            subprocess.run(
                ["git", "-C", str(store.repo_root), "worktree", "prune"],
                capture_output=True,
                text=True,
                check=False,
            )
            removed_worktree = True

    if delete_branch and conv.branch_name:
        br_proc = subprocess.run(
            ["git", "-C", str(store.repo_root), "branch", "-D", conv.branch_name],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if br_proc.returncode == 0:
            deleted_branch = True
        else:
            notes.append(br_proc.stderr.strip() or br_proc.stdout.strip())

    conv.status = "cleaned"
    conv.updated_at = utc_now_iso()
    store.save_conversation(conv)
    return {
        "conv_id": conv_id,
        "worktree_path": conv.worktree_path,
        "branch_name": conv.branch_name,
        "removed_worktree": removed_worktree,
        "deleted_branch": deleted_branch,
        "notes": [n for n in notes if n],
    }
