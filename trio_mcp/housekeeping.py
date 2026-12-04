"""Measure and reclaim repository-local trio state."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Thread

from trio_mcp._subprocess import CREATE_NO_WINDOW
from trio_mcp.adapters.process import SOURCE_ROOT, _terminate_process_group
from trio_mcp.config import auto_gc_enabled, load_settings
from trio_mcp.relay import _comparison_base, cleanup_worktree, worktree_unapplied_changes
from trio_mcp.store import IN_PROGRESS, ConversationRecord, TrioStore
from trio_mcp.workspace import (
    CACHE_PATHSPECS, _file_fingerprint, _is_link, _safe_target, git_patch, git_paths, git_run,
    ignored_existing_paths, ignored_untracked_paths, remove_legacy_worktree_excludes, remove_read_only, worker_patch,
)


ITEM_LIMIT = 30
CATEGORIES = ("worktrees", "unapplied_changes", "tmp", "logs", "responses", "scratch_ctx", "database")
CODEX_ROLLOUT = re.compile(r"rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)\.jsonl")
AGY_SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


def _disk_bytes(path: Path) -> int:
    try:
        info = path.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return 0
        if stat.S_ISDIR(info.st_mode):
            return sum(_disk_bytes(child) for child in path.iterdir())
        return info.st_size if stat.S_ISREG(info.st_mode) else 0
    except FileNotFoundError:
        return 0


def disk_usage(store: TrioStore) -> dict:
    subdirectories = {}
    total = 0
    if store.trio_dir.is_dir() and not _is_link(store.trio_dir):
        for child in sorted(store.trio_dir.iterdir()):
            size = _disk_bytes(child)
            total += size
            if not _is_link(child) and child.is_dir():
                subdirectories[child.name] = size
    return {"path": str(store.trio_dir), "subdirectories": subdirectories, "total_bytes": total}


def _old_conversations(conversations: list[ConversationRecord], days: int) -> set[str]:
    now = datetime.now(timezone.utc)
    old = set()
    for conv in conversations:
        if conv.status in IN_PROGRESS:
            continue
        try:
            updated = datetime.fromisoformat(conv.updated_at)
        except ValueError:
            continue
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        if (now - updated).total_seconds() > days * 86400:
            old.add(conv.conv_id)
    return old


def _git_worktrees(store: TrioStore) -> tuple[set[Path], set[Path]]:
    registered, prunable = set(), set()
    for entry in git_run(store.repo_root, "worktree", "list", "--porcelain", "-z").stdout.split("\0"):
        if entry.startswith("worktree "):
            path = Path(entry.removeprefix("worktree "))
            registered.add(path)
        elif entry.startswith("prunable"):
            prunable.add(path)
    return registered, prunable


def _matches_applied_patch(
    store: TrioStore, conv: ConversationRecord, path: Path, branch_ref: str | None, blocks: list[str],
) -> bool:
    if not conv.applied_at:
        return False
    if not conv.applied_patch_hash:
        return True
    if path.is_dir():
        ignored = ignored_existing_paths(path, blocks)
        patch, _ = worker_patch(path, _comparison_base(conv), ignored_outputs=ignored)
    elif branch_ref:
        patch = git_patch(store.repo_root, _comparison_base(conv), branch_ref)
        if not patch:
            return True
    else:
        return True
    return hashlib.sha256(patch).hexdigest() == conv.applied_patch_hash


def start_auto_gc(repo_root: Path) -> None:
    """Start a bounded housekeeping pass without waiting for it."""
    def run() -> None:
        try:
            if not auto_gc_enabled(load_settings(repo_root)):
                return
            code = (
                f"import sys,tempfile;sys.path.insert(0,{str(SOURCE_ROOT)!r});"
                "from pathlib import Path;"
                "from trio_mcp.housekeeping import collect_light_garbage;"
                "tempfile.tempdir=str(Path(sys.argv[1])/'.trio'/'tmp');"
                "collect_light_garbage(Path(sys.argv[1]))"
            )
            with subprocess.Popen(
                [sys.executable, "-I", "-c", code, str(repo_root)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW, start_new_session=os.name != "nt",
            ) as proc:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    _terminate_process_group(proc)
        except (OSError, ValueError, RuntimeError):
            pass

    try:
        Thread(target=run).start()
    except RuntimeError:
        pass


def collect_light_garbage(repo_root: Path) -> None:
    store = TrioStore(repo_root, read_only=True)
    for path in (store.trio_dir, store.db_path, store.tmp_dir, store.worktrees_dir):
        if _is_link(path) or path.resolve() != path:
            return
    conversations = store.list_conversations(limit=-1)
    writer = TrioStore(repo_root)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).timestamp()
    for conv in conversations:
        if conv.status in IN_PROGRESS:
            continue
        path = store.tmp_dir / conv.conv_id
        if path.parent == store.tmp_dir and path.is_dir() and path.resolve() == path and not _is_link(path):
            try:
                with writer.write_transaction():
                    if writer.get_conversation(conv.conv_id).status not in IN_PROGRESS:
                        shutil.rmtree(path, onerror=remove_read_only)
            except (KeyError, OSError, RuntimeError):
                pass

        if not (conv.worktree_path and conv.applied_at and conv.applied_patch_hash and not conv.cleaned):
            continue
        try:
            if datetime.fromisoformat(conv.applied_at).timestamp() >= cutoff:
                continue
            with writer.write_transaction():
                _reclaim_applied_worktree(writer, conv, cutoff)
        except (KeyError, OSError, RuntimeError, ValueError):
            pass


def _reclaim_applied_worktree(store: TrioStore, candidate: ConversationRecord, cutoff: float) -> None:
    path = Path(candidate.cwd)
    branch = f"trio/{path.name}"
    if path.parent != store.worktrees_dir or path.resolve() != path or _is_link(path):
        return
    group = store.conversations_at_worktree(str(path))
    if any(conv.status in IN_PROGRESS or conv.pending_ignored_paths for conv in group):
        return
    conv = next((conv for conv in group if conv.conv_id == candidate.conv_id), None)
    if not (
        conv and conv.worktree_path == str(path) and not conv.cleaned
        and conv.applied_at and conv.applied_patch_hash and conv.branch_name == branch
        and datetime.fromisoformat(conv.applied_at).timestamp() < cutoff
    ):
        return
    ref = f"refs/heads/{branch}"
    sha = git_run(store.repo_root, "rev-parse", "--verify", ref, check=False).stdout.strip()
    if path.is_dir():
        if sha and sha != git_run(path, "rev-parse", "HEAD").stdout.strip():
            return
        # Patch delivery takes the working copy. Preserve a distinct staged version.
        staged = git_paths(path, "diff", "--cached", "--name-only", "--no-renames", "--", *CACHE_PATHSPECS)
        unstaged = git_paths(path, "diff", "--name-only", "--no-renames", "--", *CACHE_PATHSPECS) if staged else []
        if set(staged).intersection(unstaged):
            return
        for relative in ignored_untracked_paths(path):
            delivered = _file_fingerprint(_safe_target(store.repo_root, relative))
            source = _file_fingerprint(_safe_target(path, relative))
            if delivered is None or source is None or delivered[1:] != source[1:]:
                return
    blocks = sorted({item for sibling in group for item in sibling.block_paths})
    if _matches_applied_patch(store, conv, path, ref if sha else None, blocks):
        cleanup_worktree(store, conv.conv_id, force=True, preserve_age=True)


def _session_files(root: Path, *, max_depth: int | None = None):
    if _is_link(root) or root.resolve() != root:
        return
    for directory, dirs, files in os.walk(root):
        parent = Path(directory)
        dirs[:] = sorted(name for name in dirs if not _is_link(parent / name))
        if max_depth is not None and len(parent.relative_to(root).parts) >= max_depth:
            dirs.clear()
        for name in sorted(files):
            path = parent / name
            if not _is_link(path) and path.is_file():
                yield path


def _external_sessions(eligible: set[tuple[str, str]]):
    home = Path.home().resolve()
    if any(harness == "codex" for harness, _ in eligible):
        for path in _session_files(home / ".codex" / "sessions"):
            match = CODEX_ROLLOUT.fullmatch(path.name)
            if match and (key := ("codex", match[1])) in eligible:
                yield key, path, True
    if any(harness == "claude" for harness, _ in eligible):
        projects = home / ".claude" / "projects"
        for path in _session_files(projects, max_depth=1):
            if path.parent != projects and path.suffix == ".jsonl" and (key := ("claude", path.stem)) in eligible:
                yield key, path, True
    for key in sorted(eligible):
        harness, session_id = key
        if harness != "agy" or not AGY_SESSION_ID.fullmatch(session_id):
            continue
        # agy's CLI stores the conversation DB and per-session artifacts separately from the IDE.
        root = home / ".gemini" / "antigravity-cli"
        path = root / "conversations" / f"{session_id}.db"
        if _is_link(path) or path.resolve() != path or not path.is_file():
            continue
        # SQLite sidecars can still be in use by the harness. Leave them and their DB together.
        if any(path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
            yield key, None, False
            continue
        for artifact in _session_files(root / "brain" / session_id):
            yield key, artifact, False
        yield key, path, True


def collect_garbage(
    repo: Path, *, older_than_days: int = 7, apply: bool = False, include_unapplied: bool = False,
    prune_db: bool = False, external: bool = False,
) -> dict:
    if older_than_days < 0:
        raise ValueError("older_than_days must be nonnegative.")
    store = TrioStore(repo, read_only=not apply)
    roots = (store.trio_dir, store.worktrees_dir, store.tmp_dir, store.logs_dir, store.responses_dir, store.scratch_ctx_dir)
    for path in (*roots, store.db_path):
        if _is_link(path) or path.resolve() != path:
            raise ValueError(f"Trio state path resolves outside its expected location: {path}")

    if apply:
        git_run(store.repo_root, "rev-parse", "--git-dir")
        before = _disk_bytes(store.db_path) if prune_db else 0
        with store.write_transaction():
            categories, errors = _collect(store, older_than_days, include_unapplied, prune_db, external)
        if prune_db:
            try:
                store.vacuum()
                categories["database"]["bytes"] = max(0, before - _disk_bytes(store.db_path))
            except sqlite3.Error as exc:
                errors.append(f"Could not vacuum state.db: {exc}")
    else:
        categories, errors = _collect(store, older_than_days, include_unapplied, prune_db, external)

    included = [stats for name, stats in categories.items() if name != "unapplied_changes" or include_unapplied]
    return {
        "ok": not errors,
        "dry_run": not apply,
        "include_unapplied": include_unapplied,
        "categories": categories,
        "total": {key: sum(stats[key] for stats in included) for key in ("count", "bytes")},
        **({"errors": errors[:ITEM_LIMIT], "errors_total": len(errors)} if errors else {}),
    }


def _collect(
    store: TrioStore, older_than_days: int, include_unapplied: bool, prune_db: bool, external: bool,
) -> tuple[dict, list[str]]:
    dry_run = store.read_only
    categories = {name: {"count": 0, "bytes": 0} for name in CATEGORIES}
    if external:
        categories["external_sessions"] = {"count": 0, "bytes": 0, "busy_agy_sessions": 0}
    if dry_run:
        for stats in categories.values():
            stats.update(items=[], omitted=0)
    errors = []
    remaining = set()
    if not dry_run:
        try:
            remove_legacy_worktree_excludes(store.repo_root)
        except (OSError, RuntimeError) as exc:
            errors.append(f"Could not remove legacy cache rules from info/exclude: {exc}")

    def record(category: str, name: str, size: int) -> None:
        stats = categories[category]
        stats["count"] += 1
        stats["bytes"] += size
        if dry_run:
            if len(stats["items"]) < ITEM_LIMIT:
                stats["items"].append(name)
            else:
                stats["omitted"] += 1

    conversations = store.list_conversations(limit=-1)
    active = [conv for conv in conversations if conv.status in IN_PROGRESS]
    active_ids = {conv.conv_id for conv in active}
    active_paths = {
        Path(path).resolve() for conv in active for path in (conv.cwd, conv.worktree_path) if path
    }
    old = _old_conversations(conversations, older_than_days)

    registered, prunable = _git_worktrees(store)
    refs = git_run(store.repo_root, "for-each-ref", "--format=%(refname)", "refs/heads/trio/").stdout.splitlines()
    branches = {ref.removeprefix("refs/heads/") for ref in refs}
    groups = defaultdict(list)
    for conv in conversations:
        if conv.worktree_path or conv.branch_name:
            path = Path(conv.worktree_path) if conv.worktree_path else store.worktrees_dir / conv.conv_id
            groups[path].append(conv)

    for path, group in sorted(groups.items()):
        ids = {conv.conv_id for conv in group}
        existing_branches = {conv.branch_name for conv in group if conv.branch_name in branches}
        if not (path.exists() or _is_link(path) or path in registered or existing_branches):
            continue
        remaining.update(ids)
        if ids & active_ids or any(cwd.is_relative_to(path) for cwd in active_paths):
            continue
        branch = f"trio/{path.name}"
        if (path.parent != store.worktrees_dir or path.resolve() != path or _is_link(path)
                or any(conv.branch_name not in {None, branch} for conv in group)):
            errors.append(f"Unexpected recorded worker path or branch: {path}")
            continue
        blocks = sorted({block for conv in group for block in conv.block_paths})
        pending = sorted({item for conv in group for item in conv.pending_ignored_paths if (path / item).exists()})
        branch_ref = f"refs/heads/{branch}" if branch in existing_branches else None
        try:
            applied = None if pending else next((
                conv for conv in group if _matches_applied_patch(store, conv, path, branch_ref, blocks)
            ), None)
            if applied is None and not ids <= old:
                continue
            conv = next((conv for conv in group if conv.worktree_path and conv.branch_name), applied or group[0])
            dirty = False
            if applied is None:
                dirty_files, ahead = worktree_unapplied_changes(
                    store, conv.model_copy(update={"block_paths": blocks}), path, branch_ref,
                )
                dirty = bool(dirty_files or ahead or pending)
            category = "unapplied_changes" if dirty else "worktrees"
            name = path.relative_to(store.repo_root).as_posix() if path.exists() or path in registered else branch
            size = _disk_bytes(path)
            selected = not dirty or include_unapplied
            if selected and not dry_run:
                result = cleanup_worktree(store, conv.conv_id, force=bool(applied or dirty), preserve_age=True)
                if not result["cleaned"]:
                    detail = "; ".join(result.get("notes", [])) or result.get("hint", "could not clean up worktree")
                    errors.append(f"{name}: {detail}")
                    continue
            if selected:
                remaining.difference_update(ids)
            record(category, name, size)
        except (OSError, RuntimeError, ValueError) as exc:
            errors.append(f"{path}: {exc}")

    names = {os.path.normcase(conv.conv_id): conv.conv_id for conv in conversations}
    for category in ("tmp", "logs", "responses", "scratch_ctx"):
        directory = store.trio_dir / category
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            key = os.path.normcase(path.name)
            if category == "logs":
                owners = {conv_id for name, conv_id in names.items() if name in key}
            else:
                if category == "responses":
                    key = key.removesuffix(".md") if key.endswith(".md") else ""
                owners = {names[key]} if key in names else set()
                if category == "scratch_ctx" and key.startswith("agy_") and key[4:] in names:
                    owners.add(names[key[4:]])
            is_directory = category in {"tmp", "scratch_ctx"}
            if is_directory:
                owners_eligible = not owners & active_ids if category == "tmp" else owners <= old
                eligible = owners_eligible and not any(cwd.is_relative_to(path) for cwd in active_paths)
            else:
                eligible = bool(owners) and owners <= old
            if not eligible or _is_link(path) or not (path.is_dir() if is_directory else path.is_file()):
                remaining.update(owners)
                continue
            name = path.relative_to(store.repo_root).as_posix()
            try:
                size = _disk_bytes(path)
                if not dry_run:
                    if is_directory:
                        shutil.rmtree(path, onerror=remove_read_only)
                    else:
                        path.unlink(missing_ok=True)
                record(category, name, size)
            except (OSError, RuntimeError) as exc:
                remaining.update(owners)
                errors.append(f"{name}: {exc}")

    if not dry_run and not any(cwd.is_relative_to(path) for path in prunable for cwd in active_paths):
        try:
            git_run(store.repo_root, "worktree", "prune", "--expire", "now")
        except RuntimeError as exc:
            errors.append(str(exc))

    if external:
        owners = defaultdict(set)
        for conv in conversations:
            if conv.remote_session_id:
                owners[(conv.harness, conv.remote_session_id)].add(conv.conv_id)
        eligible = {key for key, ids in owners.items() if ids <= old}
        removed, failed = set(), set()
        for key, path, primary in _external_sessions(eligible):
            if path is None:
                categories["external_sessions"]["busy_agy_sessions"] += 1
                remaining.update(owners[key])
                continue
            try:
                if key in failed and key[0] == "agy" and primary:
                    continue
                if _is_link(path) or path.resolve() != path:
                    raise OSError("Session path changed during collection.")
                size = path.stat().st_size
                if not dry_run:
                    path.unlink()
                    if primary:
                        removed.add(key)
                record("external_sessions", str(path), size)
            except OSError as exc:
                failed.add(key)
                remaining.update(owners[key])
                errors.append(f"{path}: {exc}")
        for key in removed - failed:
            for conv_id in owners[key]:
                conv = store.get_conversation(conv_id)
                conv.remote_session_id = None
                store.save_conversation(conv)

    if prune_db:
        expired = sorted(old - remaining)
        if not dry_run and expired:
            store.delete_conversations(expired)
        for conv_id in expired:
            # SQLite only exposes the physical savings after VACUUM.
            record("database", conv_id, 0)
    return categories, errors
