"""Core three-harness relay: lossless ask/reply, sandboxed worktree dispatch, and calibrated review."""

from __future__ import annotations

import json
import os
import re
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

    store.init_workspace()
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
        effort=eff_effort,
        model=eff_model,
        timeout_sec=eff_timeout,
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
        created_at=now,
        updated_at=now,
    )
    if background:
        job_file = store.logs_dir / f"{conv_id}.job.json"
        job_payload = {
            "harness": harness_name,
            "prompt": prompt,
            "cwd": str(target_cwd),
            "worktree_path": conv.worktree_path,
            "model": eff_model,
            "effort": eff_effort,
            "timeout_sec": eff_timeout,
            "run_id": run_id,
        }
        conv.status = "running"
        conv.last_summary = f"Running in background ({harness_name}, effort={eff_effort})..."
        store.save_conversation(conv)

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
            popen_kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            )
        else:
            popen_kwargs["start_new_session"] = True

        try:
            job_file.write_text(json.dumps(job_payload, ensure_ascii=False), encoding="utf-8")
            with (store.logs_dir / f"{conv_id}.worker.log").open("ab") as log_file:
                proc = subprocess.Popen(
                    [sys.executable, "-P", "-m", "trio_mcp.worker", str(store.repo_root), conv_id, str(job_file)],
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    **popen_kwargs,
                )
        except OSError as exc:
            store.fail_running_worker(conv_id, None, f"Could not launch background worker: {exc}")
        else:
            store.set_worker_pid(conv_id, proc.pid)
        return RelayOutcome(conversation=store.get_conversation(conv_id))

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
    diff_stat, diff_excerpt = capture_git_diff(target_cwd, base_sha) if base_sha else ("", "")

    conv.harness = adapter.name
    conv.remote_session_id = turn.session_id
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
    if conv.status == "running" and conv.pid is not None and not is_pid_alive(conv.pid):
        store.fail_running_worker(conv.conv_id, conv.pid, "Worker process exited unexpectedly (orphaned)")
        return store.get_conversation(conv.conv_id)
    return conv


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
    conv = refresh_worker_status(store, store.get_conversation(conv_id))
    cwd = Path(conv.cwd)
    if not cwd.is_dir():
        raise RuntimeError(f"Working directory for {conv_id} no longer exists: {cwd}")
    if conv.status == "running":
        raise RuntimeError(f"Conversation {conv_id} is still running in the background; check status first.")
    if not conv.remote_session_id:
        raise RuntimeError(f"Conversation {conv_id} has no remote_session_id to resume.")

    adapter = adapter_override or get_adapter(conv.harness)
    sandbox = "workspace-write" if conv.mode == "dispatch" else "read-only"
    eff_effort = effort if effort is not None else conv.effort
    if eff_effort is None:
        eff_effort = "medium" if conv.mode == "ask" else "high"
    eff_model = model if model is not None else conv.model
    eff_timeout = timeout_sec if timeout_sec is not None else conv.timeout_sec
    if eff_timeout is None:
        eff_timeout = 600 if conv.mode == "dispatch" else 300
    run_id = f"reply_{conv_id}_t{conv.turn_count + 1}"

    turn = adapter.run_turn(
        prompt=message,
        cwd=cwd,
        sandbox=sandbox,
        session_id=conv.remote_session_id,
        model=eff_model,
        effort=eff_effort,
        logs_dir=store.logs_dir,
        run_id=run_id,
        timeout_sec=eff_timeout,
    )
    diff_stat, diff_excerpt = ("", "")
    if conv.mode == "dispatch" and conv.worktree_path and cwd.is_dir():
        diff_stat, diff_excerpt = capture_git_diff(cwd, conv.base_sha or "HEAD")

    conv.turn_count += 1
    conv.remote_session_id = turn.session_id or conv.remote_session_id
    conv.effort = eff_effort
    conv.model = eff_model
    conv.timeout_sec = eff_timeout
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
        match = re.search(r"\b(PASS|REVISE)\b", line.replace("**", "").replace("__", "").replace("`", ""), re.I)
        if match:
            return match.group(1).upper()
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

    if not diff_stat.strip() and not diff_excerpt.strip():
        conv = ConversationRecord(
            conv_id=conv_id,
            harness=adapter.name,
            role=norm_role,
            mode="review",
            cwd=str(review_root),
            effort=eff_effort,
            model=eff_model,
            timeout_sec=eff_timeout,
            base_sha=base_sha,
            status="active",
            last_summary="PASS (no changes to review)",
            last_response="PASS\nNo changes detected relative to the review base.",
            created_at=now,
            updated_at=now,
        )
        store.record_review_outcome(review_key, "PASS")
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
    revise_count = (
        store.record_review_outcome(review_key, verdict) if turn.ok else store.get_revise_count(review_key)
    )

    advisory: str | None = None
    if turn.ok and verdict == "REVISE" and revise_count >= 2:
        advisory = (
            f"This review target has received {revise_count} consecutive REVISE verdicts. "
            "Escalate to human judgment instead of looping automatically."
        )

    conv = ConversationRecord(
        conv_id=conv_id,
        harness=adapter.name,
        role=norm_role,
        mode="review",
        remote_session_id=turn.session_id,
        cwd=str(review_root),
        effort=eff_effort,
        model=eff_model,
        timeout_sec=eff_timeout,
        base_sha=base_sha,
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
    stat, excerpt = capture_git_diff(target, conv.base_sha or "HEAD")
    return conv, stat, excerpt


def cleanup_worktree(
    store: TrioStore, conv_id: str, *, delete_branch: bool = True, force: bool = False,
) -> dict[str, Any]:
    """Remove an isolated git worktree and optionally delete its temporary branch."""
    conv = refresh_worker_status(store, store.get_conversation(conv_id))
    if conv.status == "running":
        raise RuntimeError(f"Worker {conv_id} is still running; check status before cleanup.")

    wt_path = Path(conv.worktree_path) if conv.worktree_path else None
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
        conv.status = "cleaned"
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
