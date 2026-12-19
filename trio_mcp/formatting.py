"""Conversation output shared by MCP and the CLI."""

from __future__ import annotations

import os
import re
import shlex
import sqlite3
import stat
import sys
from pathlib import Path

from trio_mcp.acceptance import ACCEPTANCE_FAILED
from trio_mcp.relay import reply_eligible, retry_eligible
from trio_mcp.runner import read_log_tail, refresh_worker_status
from trio_mcp.store import IN_PROGRESS, ConversationRecord, StoreBusyError, TrioStore

MAX_RESULT_ITEMS = 30


def _command_str(args: list[str]) -> str:
    if os.name != "nt":
        return shlex.join(args)
    # Commands on Windows are PowerShell syntax. Single quotes preserve literal paths.
    quoted = [
        arg if re.fullmatch(r"[A-Za-z0-9_./:-]+", arg) else "'" + arg.replace("'", "''") + "'"
        for arg in args
    ]
    return ("& " if quoted[0] != args[0] else "") + " ".join(quoted)


def _cli_command(store: TrioStore, *args: str) -> str:
    # Use the server's interpreter without importing a package from the caller's working directory.
    return _command_str([Path(sys.executable).as_posix(), "-P", "-m", "trio_mcp.cli",
                         *args, "--repo", store.repo_root.as_posix()])


def add_changed_paths(data: dict, paths: list[str], total: int) -> None:
    if paths:
        data["changed_paths"] = paths[:MAX_RESULT_ITEMS]
    if total > MAX_RESULT_ITEMS:
        data["changed_paths_total"] = total


def compact_warnings(warnings: list[str]) -> list[str]:
    return [warning[:300] for warning in warnings[:5]]


_ERROR_CODES = {
    KeyError: "not_found",
    ValueError: "invalid_argument",
    PermissionError: "permission_denied",
    StoreBusyError: "busy",
    RuntimeError: "operation_failed",
    OSError: "operation_failed",
    sqlite3.Error: "operation_failed",
}
TOOL_ERRORS = tuple(_ERROR_CODES)


def exception_result(exc: Exception, conv_id: str | list[str] | None = None) -> dict:
    code = next(code for kind, code in _ERROR_CODES.items() if isinstance(exc, kind))
    message = str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)
    return error_result(code, message, conv_id if isinstance(conv_id, str) else None)


def error_result(code: str, error: str, conv_id: str | None = None) -> dict:
    data = {"status": "failed", "error_code": code, "error": error}
    if conv_id:
        data["conv_id"] = conv_id
    return data


def status_record(store: TrioStore, conv: ConversationRecord) -> dict:
    """Keep the CLI record shape while applying the same reply policy as MCP."""
    return {**conv.model_dump(exclude={"resumable"}), "resumable": reply_eligible(store, conv)}


def response_result(conv: ConversationRecord) -> dict:
    # A running follow-up can still have the preceding turn's answer in SQLite.
    if conv.status in IN_PROGRESS:
        return {"conv_id": conv.conv_id, "status": "running"}
    data = {"conv_id": conv.conv_id, "status": conv.status, "last_response": conv.last_response}
    for key in ("verdict", "error_code", "error"):
        if value := getattr(conv, key):
            data[key] = value
    return data


def read_results(
    store: TrioStore, ids: list[str], *, full: bool = False, response_only: bool = False,
) -> list[dict]:
    """Take a nonblocking snapshot in input order. A missing ID does not hide peers."""
    if not ids or any(not cid.strip() for cid in ids):
        raise ValueError("Supply one or more non-empty conversation IDs.")
    read = store.get_response if response_only else store.get_conversation
    results = {}
    for cid in dict.fromkeys(ids):
        try:
            conv = refresh_worker_status(store, read(cid))
            item = response_result(conv) if response_only else conversation_result(
                store, conv, full=full, batch=len(ids) > 1,
            )
        except StoreBusyError:
            # All IDs share one database. Never multiply a busy timeout by batch size.
            raise
        except TOOL_ERRORS as exc:
            item = exception_result(exc, cid)
        results[cid] = item
    return [results[cid] for cid in ids]


def _matches_response(path: Path, text: str) -> bool:
    """A failed follow-up write can leave the previous turn's Markdown in place."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        chunk = 64 * 1024
        with path.open(encoding="utf-8", newline="") as file:
            for start in range(0, len(text), chunk):
                if file.read(chunk) != text[start:start + chunk]:
                    return False
            return not file.read(1)
    except (OSError, UnicodeError):
        return False


def conversation_result(
    store: TrioStore, conv: ConversationRecord, *, full: bool = False, row: bool = False, batch: bool = False,
) -> dict:
    running = conv.status in IN_PROGRESS
    data = {"conv_id": conv.conv_id, "status": "running" if running and not full else conv.status}
    use_response = not running and bool(conv.last_response.strip())
    text = conv.last_response if use_response else conv.last_summary
    summary = text.strip() if use_response else text
    if conv.error_code == ACCEPTANCE_FAILED:
        summary = conv.last_summary if conv.last_summary.startswith("ACCEPTANCE FAILED") else f"ACCEPTANCE FAILED. {summary}"
    if not running:
        for key in ("error_code", "verdict"):
            if value := getattr(conv, key):
                data[key] = value
    if row:
        data.update(harness=conv.harness, mode=conv.mode, summary=summary[:200])
        if conv.peer:
            data["peer"] = conv.peer
        elif conv.role:
            data["role"] = conv.role
        return data
    if running:
        if not full:
            if conv.warnings:
                data["warnings"] = compact_warnings(conv.warnings)
            return data
        data.update(
            cancel_cmd=_cli_command(store, "cancel", conv.conv_id),
            command_shell="powershell" if os.name == "nt" else "sh",
        )
        summary = f"Still running ({conv.harness})."
        if conv.status == "queued" and conv.snapshot and not conv.worktree_path:
            summary = f"Preparing worktree and {conv.snapshot} snapshot. {summary}"

    if not running and conv.error:
        data["error"] = conv.error
    if conv.warnings:
        data["warnings"] = conv.warnings if full else compact_warnings(conv.warnings)
    if full:
        data["summary"] = summary[:600]
        for key in (
            "peer", "role", "harness", "mode", "model", "effort", "timeout_sec", "design_doc",
            "cwd", "worktree_path", "branch_name", "turn_count", "last_response", "diff_stat",
            "diff_excerpt", "updated_at",
        ):
            if running and key == "last_response":
                continue
            if value := getattr(conv, key):
                data[key] = value
        if conv.acceptance is not None:
            data["acceptance"] = conv.acceptance.model_dump()
        if conv.status != "done" or conv.error_code or not conv.last_response.strip():
            if tail := read_log_tail(store, conv, 20):
                data["log_tail"] = "\n".join(tail.splitlines()[-20:])[-4000:]
    else:
        limit = 600 if batch else (6000 if conv.role == "design" else 4000)
        if len(text) > limit:
            preview = summary if conv.error_code == ACCEPTANCE_FAILED else text
            data.update(summary=preview[:300], truncated=True, response_chars=len(text))
        else:
            data["summary"] = summary
        if not batch and conv.mode == "dispatch" and not conv.changed_paths and conv.diff_stat:
            data["diff_stat"] = conv.diff_stat[:2400]
            if len(conv.diff_stat) > 2400:
                data["truncated"] = True

    if full or "response_chars" in data:
        path = store.response_path(conv.conv_id)
        if (running and not path.exists()) or (use_response and _matches_response(path, text)):
            data["response_path"] = str(path)
    if full or conv.mode == "dispatch":
        add_changed_paths(data, conv.changed_paths, len(conv.changed_paths))
    if (
        conv.mode == "dispatch" and conv.worktree_path and not conv.applied_at
        and conv.status == "done" and conv.error_code is None and conv.diff_status == "changed"
    ):
        data["next"] = "trio_apply"
    if not running and (full or conv.status != "done" or not conv.last_response.strip()):
        if reply_eligible(store, conv):
            data["resumable"] = True
        # Verifying a worktree retry walks Git state. Do that only on an actual retry.
        if not (conv.mode == "dispatch" and conv.worktree_path) and retry_eligible(store, conv):
            data["retryable"] = True
    return data
