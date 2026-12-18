"""Prepare snapshots, collect changes, and deliver worktree patches."""

from __future__ import annotations

import hashlib
import logging
import os
import shlex
import shutil
import subprocess
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from trio_mcp.acceptance import ACCEPTANCE_FAILED, run_acceptance
from trio_mcp.adapters import TurnResult
from trio_mcp.adapters.base import HOST_LIMIT
from trio_mcp.config import load_settings, snapshot_limit
from trio_mcp.store import IN_PROGRESS, ConversationRecord, StoreBusyError, TrioStore, utc_now_iso
from trio_mcp.workspace import (
    CACHE_PATHSPECS, apply_worker_patch, changed_git_paths, commit_snapshot,
    copy_ignored_file, file_fingerprints, forbidden_write_paths, git_patch, git_paths,
    find_git_root, git_root, git_run as _git, ignored_file_metadata, is_cache_artifact,
    matching_ignored_paths, remove_legacy_worktree_excludes, remove_read_only,
    untracked_paths, worker_patch,
)

logger = logging.getLogger(__name__)
IGNORED_REPORT_LIMIT = 30
DIFF_PREVIEW_CHARS = 16_000
IN_PLACE_WARNING = "In-place dispatch overlaps with active worker "


def capture_git_diff(
    work_dir: Path, base_ref: str = "HEAD",
) -> tuple[str, str]:
    """Capture committed and uncommitted changes relative to base_ref, plus untracked text."""
    if base_ref == "HEAD" and _git(work_dir, "rev-parse", "--verify", "HEAD", check=False).returncode:
        # An unborn branch has no HEAD. Compare against Git's empty tree.
        base_ref = _git(work_dir, "hash-object", "-t", "tree", os.devnull).stdout.strip()
    stat = _git(work_dir, "diff", "--stat", "--no-ext-diff", "--no-textconv", base_ref, "--", *CACHE_PATHSPECS).stdout
    diff_parts = [_git(
        work_dir, "diff", "--no-color", "--no-ext-diff", "--no-textconv", base_ref, "--", *CACHE_PATHSPECS,
    ).stdout]
    untracked = sorted(set(untracked_paths(work_dir)))
    used = len(diff_parts[0])
    for rel in untracked:
        if used > DIFF_PREVIEW_CHARS:
            break
        target = work_dir / rel
        if not target.is_symlink() and target.is_file():
            with target.open(encoding="utf-8", errors="replace") as file:
                preview = file.read(2500)
            diff_parts.append(f"\n--- /dev/null\n+++ b/{rel}\n{preview}\n")
            used += len(diff_parts[-1])
    status = [f"?? {rel}" for rel in untracked]
    return "\n".join(status + ([stat.strip()] if stat else [])), diff_excerpt("".join(diff_parts))


def diff_excerpt(diff: str, limit: int = DIFF_PREVIEW_CHARS) -> str:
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


def needs_worktree_prep(conv: ConversationRecord) -> bool:
    return conv.mode == "dispatch" and conv.snapshot is not None and conv.worktree_path is None


def remove_preparing_worktree(store: TrioStore, conv_id: str) -> None:
    """Reclaim only the deterministic worktree and branch owned by a new dispatch."""
    with store.worktree_lock():
        _remove_preparing_worktree(store, conv_id)


def _remove_preparing_worktree(store: TrioStore, conv_id: str) -> None:
    path = (store.worktrees_dir / conv_id).resolve()
    if path.parent != store.worktrees_dir.resolve():
        raise ValueError(f"Unexpected worktree path: {path}")
    _git(store.repo_root, "worktree", "remove", "--force", str(path), check=False)
    if path.exists():
        # Git may have been stopped before writing the worktree's .git file.
        shutil.rmtree(path, onerror=remove_read_only)
    _git(store.repo_root, "worktree", "prune")
    _git(store.repo_root, "branch", "-D", f"trio/{conv_id}", check=False)


def prepare_dispatch_worktree(store: TrioStore, conv: ConversationRecord) -> None:
    with store.worktree_lock():
        _prepare_dispatch_worktree(store, conv)


def _prepare_dispatch_worktree(store: TrioStore, conv: ConversationRecord) -> None:
    limit = snapshot_limit(load_settings(store.repo_root)) if conv.snapshot == "working" else 0
    try:
        path, branch, base, snapshot, overlay, skipped = _create_isolated_worktree(
            store, conv.conv_id, conv.snapshot, limit,
        )
    except Exception:
        remove_preparing_worktree(store, conv.conv_id)
        raise
    conv.cwd = conv.worktree_path = str(path)
    conv.branch_name, conv.base_sha, conv.snapshot_sha = branch, base, snapshot
    conv.snapshot_overlay_hash, conv.snapshot_skipped_paths = overlay, skipped
    if skipped:
        conv.warnings.append(f"Working snapshot skipped missing files or files over the {limit}-byte untracked budget: {', '.join(skipped)}")


def comparison_base(conv: ConversationRecord) -> str:
    return conv.snapshot_sha or conv.base_sha or "HEAD"


def worktree_changes(cwd: Path, base: str) -> set[str]:
    # A working file can match the base even when its staged version differs.
    staged = git_paths(
        cwd, "diff", "--cached", "--name-only", "--no-renames", "--ignore-submodules=none", base, "--", *CACHE_PATHSPECS,
    )
    return set(staged) | set(changed_git_paths(cwd, base)) | set(changed_git_paths(cwd, base, "HEAD"))


def has_clean_diff(conv: ConversationRecord) -> bool:
    return conv.diff_status == "clean" and not (conv.changed_paths or conv.diff_stat or conv.diff_excerpt)


def dispatch_prompt(prompt: str, conv: ConversationRecord) -> str:
    if conv.extra_read_dirs:
        directories = "\n".join(conv.extra_read_dirs)
        prompt += f"\n\nUse the following directories for read-only input, including when using Bash:\n{directories}"
    return prompt


def dispatch_file_fingerprints(cwd: Path) -> dict | None:
    try:
        return file_fingerprints(cwd)
    except (OSError, RuntimeError):
        logger.debug("Could not fingerprint in-place dispatch in %s", cwd, exc_info=True)
        return None


def in_place_retry_state(cwd: Path) -> tuple[str, set[str], dict[str, tuple[int, ...]]] | None:
    # Direct dispatches normally report Git-visible changes. Also check ignored files and
    # the index before replaying a host-limit failure in the user's checkout.
    try:
        head = _git(cwd, "rev-parse", "--verify", "HEAD", check=False).stdout
        staged = set(git_paths(cwd, "ls-files", "--stage", "--", *CACHE_PATHSPECS))
        ignored = ignored_file_metadata(cwd)
        return head, staged, ignored
    except (OSError, RuntimeError):
        logger.debug("Could not verify in-place retry state in %s", cwd, exc_info=True)
        return None


def finish_dispatch(
    conv: ConversationRecord, turn: TurnResult, cwd: Path, before: dict | None, timeout: int, repo_root: Path,
    *, retry_state: tuple[str, set[str], dict[str, tuple[int, ...]]] | None = None,
) -> None:
    conv.changed_paths = []
    conv.diff_stat = conv.diff_excerpt = ""
    conv.diff_status = "unknown"
    conv.warnings = [warning for warning in conv.warnings if not warning.startswith("Could not determine dispatch diff")]
    conv.acceptance = None
    base = conv.snapshot_sha or conv.base_sha
    if conv.worktree_path and base:
        try:
            if find_git_root(cwd) != cwd.resolve():
                raise RuntimeError(f"Worktree is no longer a Git root: {cwd}")
            conv.changed_paths = sorted(worktree_changes(cwd, base))
            conv.diff_stat, conv.diff_excerpt = capture_git_diff(cwd, base)
        except (OSError, RuntimeError) as exc:
            logger.debug("Could not collect worktree diff in %s: %s", cwd, exc, exc_info=True)
        else:
            conv.diff_status = "changed" if conv.changed_paths or conv.diff_stat or conv.diff_excerpt else "clean"
    elif not conv.worktree_path and before is not None:
        after = dispatch_file_fingerprints(cwd)
        if after is not None:
            observed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
            head_changed = False
            verified = True
            if turn.error_code == HOST_LIMIT:
                after_retry = in_place_retry_state(cwd)
                verified = retry_state is not None and after_retry is not None
                if retry_state is not None and after_retry is not None:
                    old_head, old_index, old_ignored = retry_state
                    new_head, new_index, new_ignored = after_retry
                    head_changed = old_head != new_head
                    observed.update(entry.split("\t", 1)[1] for entry in old_index ^ new_index)
                    observed.update(
                        path for path in old_ignored.keys() | new_ignored.keys() if old_ignored.get(path) != new_ignored.get(path)
                    )
            conv.changed_paths = sorted(observed)
            conv.diff_stat = "\n".join(conv.changed_paths)
            if conv.changed_paths or head_changed:
                conv.diff_status = "changed"
            elif verified:
                conv.diff_status = "clean"
    if conv.diff_status == "unknown":
        conv.warnings.append("Could not determine dispatch diff. Inspect the working directory for changes.")
    if conv.accept_cmd and turn.ok and not turn.timed_out and turn.error_code != HOST_LIMIT:
        conv.acceptance = run_acceptance(conv.accept_cmd, cwd, timeout, repo_root)


def surface_acceptance_failure(conv: ConversationRecord) -> None:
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


def check_write_dispatch(harness: str, allowed: bool) -> list[str]:
    if os.name != "nt" or harness not in {"claude", "agy"}:
        return []
    if not allowed:
        raise PermissionError(f"Unsandboxed writes for {harness} on Windows are disabled by allow_unsandboxed_write.")
    return [f"{harness} has no OS write sandbox on Windows; review the worker diff before applying it"]


def in_place_warnings(store: TrioStore, conv: ConversationRecord) -> list[str]:
    warnings = []
    for active in store.active_runs_at(str(store.repo_root)):
        if active.worktree_path or active.mode != "dispatch" or active.conv_id == conv.conv_id:
            continue
        if active.status in IN_PROGRESS:
            warnings.append(f"{IN_PLACE_WARNING}{active.conv_id} in this repository.")
    return warnings


def resolve_extra_read_dirs(directories: list[str], worker_dir: Path) -> list[str]:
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


def check_in_place_retry(original: ConversationRecord) -> None:
    if original.status != "failed" or original.error_code != HOST_LIMIT or not has_clean_diff(original):
        raise ValueError(
            f"Cannot retry in-place dispatch {original.conv_id} without a host-limit failure and a verified clean diff. "
            "Inspect the checkout for changes and submit a new dispatch for the remaining work."
        )


def get_worktree_diff(store: TrioStore, conv_id: str) -> tuple[ConversationRecord, str, str]:
    conv = store.get_conversation(conv_id)
    target = Path(conv.worktree_path or conv.cwd)
    if not target.exists():
        return conv, conv.diff_stat, conv.diff_excerpt
    if conv.worktree_path and find_git_root(target) != target.resolve():
        raise RuntimeError(f"Worktree is no longer a Git root: {target}")
    stat, excerpt = capture_git_diff(target, comparison_base(conv))
    return conv, stat, excerpt


def apply_worktree(
    store: TrioStore, conv_id: str, *,
    include_ignored: list[str] | None = None, overwrite_ignored: bool = False,
) -> dict[str, Any]:
    with store.worktree_lock():
        _refresh_worktree_runs(store, conv_id)
        return _apply_worktree(
            store, conv_id,
            include_ignored=include_ignored, overwrite_ignored=overwrite_ignored,
        )


def _apply_worktree(
    store: TrioStore, conv_id: str, *,
    include_ignored: list[str] | None, overwrite_ignored: bool,
) -> dict[str, Any]:
    conv = store.get_conversation(conv_id)
    if conv.mode != "dispatch" or not conv.worktree_path:
        raise ValueError(f"Conversation {conv_id} has no worker worktree.")
    target = Path(conv.worktree_path)
    if conv.cleaned or not target.is_dir():
        raise RuntimeError(f"Worktree for {conv_id} no longer exists or has been cleaned up.")
    if find_git_root(target) != target.resolve():
        raise RuntimeError(f"Worktree is no longer a Git root: {target}")
    for active in store.active_runs_at(conv.worktree_path):
        if active.status in IN_PROGRESS:
            raise RuntimeError(f"Conversation {active.conv_id} is still running in this worktree.")
    if conv.status in IN_PROGRESS:
        raise RuntimeError(f"Worker {conv_id} is still running.")
    if conv.accept_cmd and conv.acceptance is None:
        raise RuntimeError(f"Host acceptance for {conv_id} has no confirmed completion.")
    warnings = {"warnings": [conv.error]} if conv.error_code == ACCEPTANCE_FAILED and conv.error else {}
    selected = matching_ignored_paths(target, include_ignored or [])
    base = comparison_base(conv)
    patch, paths = worker_patch(target, base)
    source = git_root(store.repo_root)
    forbidden = sorted(set(forbidden_write_paths(target, paths)) | set(forbidden_write_paths(source, paths)))
    if forbidden:
        return {
            "ok": False, "conv_id": conv_id, "files_touched": [],
            "error_code": "permission_denied", "error": "Worker patch contains reserved or unsafe paths.",
            "unsafe_paths": forbidden, **warnings,
        }
    patch_hash = hashlib.sha256(patch).hexdigest()
    with ExitStack() as installation:
        def reserve_write():
            # Keep Git preflight outside SQLite. A short lock timeout must fire
            # before the first file write, never at commit after delivery.
            if store.nonblocking:
                installation.enter_context(store.write_transaction(exclusive=True))

        try:
            touched = apply_worker_patch(source, patch, paths, before_install=reserve_write)
        except StoreBusyError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            return {
                "ok": False, "conv_id": conv_id, "files_touched": [],
                "error_code": "operation_failed", "error": str(exc), **warnings,
            }
        if not touched:
            reserve_write()  # An ignored-only delivery has no patch to install.
        report = {}
        if include_ignored is not None:
            report = _deliver_ignored_files(target, source, conv, selected, overwrite_ignored)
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
        **({"ignored": report} if include_ignored is not None else {}),
        **({"error_code": "ignored_files_refused", "error": f"Refused to copy {refused} ignored file(s)."} if refused else {}),
        "applied_at": conv.applied_at,
        "hint": hint,
        **warnings,
    }


def _deliver_ignored_files(
    target: Path, source: Path, conv: ConversationRecord, paths: list[str], overwrite: bool,
) -> dict:
    forbidden = set(forbidden_write_paths(target, paths)) | set(forbidden_write_paths(source, paths))
    results = {"refused": [], "copied": [], "skipped_identical": []}
    pending = set(conv.pending_ignored_paths)
    for path in paths:
        try:
            if path in forbidden:
                raise ValueError("Path is reserved or unsafe.")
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
    return report


def worktree_unapplied_changes(
    store: TrioStore, conv: ConversationRecord, wt_path: Path | None, branch_ref: str | None,
) -> tuple[list[str], int]:
    dirty_files: list[str] = []
    refs: list[str] = []
    if wt_path and wt_path.is_dir():
        if find_git_root(wt_path) != wt_path.resolve():
            raise RuntimeError(f"Worktree is no longer a Git root: {wt_path}")
        entries = git_paths(wt_path, "status", "--porcelain", "--no-renames", "--untracked-files=all", "--", *CACHE_PATHSPECS)
        dirty_files.extend(entry[3:] for entry in entries)
        dirty_files.extend(path for path in conv.pending_ignored_paths if (wt_path / path).exists() and path not in dirty_files)
        refs.append(_git(wt_path, "rev-parse", "HEAD").stdout.strip())
    if branch_ref:
        refs.append(branch_ref)
    if not refs:
        return dirty_files, 0
    base_ref = comparison_base(conv)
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
    with store.worktree_lock():
        _refresh_worktree_runs(store, conv_id)
        return _cleanup_worktree(store, conv_id, delete_branch=delete_branch, force=force, preserve_age=preserve_age)


def _refresh_worktree_runs(store: TrioStore, conv_id: str) -> None:
    # Imported here to keep lifecycle code out of the delivery module's imports.
    from trio_mcp.runner import refresh_worker_status

    conv = refresh_worker_status(store, store.get_conversation(conv_id))
    if conv.worktree_path:
        for active in store.active_runs_at(conv.worktree_path):
            refresh_worker_status(store, active)


def _cleanup_worktree(
    store: TrioStore, conv_id: str, *, delete_branch: bool, force: bool, preserve_age: bool,
) -> dict[str, Any]:
    conv = store.get_conversation(conv_id)
    if conv.status in IN_PROGRESS:
        raise RuntimeError(f"Worker {conv_id} is still running; check status before cleanup.")

    wt_path = Path(conv.worktree_path) if conv.worktree_path else None
    if wt_path:
        for active in store.active_runs_at(str(wt_path)):
            if active.status in IN_PROGRESS:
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
            if proc.returncode and not force and wt_path.is_dir() and find_git_root(wt_path) == wt_path.resolve():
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
