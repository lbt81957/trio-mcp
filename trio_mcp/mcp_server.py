"""Stdio MCP server for the trio relay."""

from __future__ import annotations

import json
import os
import shlex
import sys
from functools import wraps
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from trio_mcp.adapters.agy import _find_agy_binary
from trio_mcp.adapters.process import resolve_cli_command
from trio_mcp.config import MODES, SUPPORTED_HARNESSES, load_settings, run_defaults, sync_wait_seconds
from trio_mcp.relay import (
    ACCEPTANCE_FAILED,
    RelayOutcome,
    apply_worktree,
    ask_peer,
    dispatch_peer,
    read_log_tail,
    reply_peer,
    refresh_worker_status,
    retry_peer,
    review_diff,
    wait_for_conversation,
)
from trio_mcp.store import IN_PROGRESS, ConversationRecord, TrioStore

mcp = MCPServer("trio-mcp")
Harness = Literal["codex", "claude", "agy"]
RepoPath = Annotated[str, Field(description="Original repository path.")]
MAX_STATUS_WAIT_SEC = 110
MAX_RESULT_ITEMS = 30

_ERROR_CODES = {
    KeyError: "not_found",
    ValueError: "invalid_argument",
    PermissionError: "permission_denied",
    RuntimeError: "operation_failed",
    OSError: "operation_failed",
}


def _json(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _handle_tool_errors(tool):
    @wraps(tool)
    def wrapped(*args, **kwargs):
        try:
            return tool(*args, **kwargs)
        except tuple(_ERROR_CODES) as exc:
            code = next(code for kind, code in _ERROR_CODES.items() if isinstance(exc, kind))
            error = str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)
            data = {"status": "failed", "error_code": code, "error": error}
            if conv_id := kwargs.get("conv_id"):
                data["conv_id"] = conv_id
            return _json(data)

    return wrapped


def _get_store(repo_path: str, *, read_only: bool = False) -> TrioStore:
    root = Path(repo_path).resolve()
    if not root.is_dir():
        raise ValueError(f"Repository directory does not exist: {root}")
    return TrioStore(root, read_only=read_only)


def _wait_command(store: TrioStore, conv_id: str) -> str:
    # Use the server's own checkout even when the interpreter has an editable install elsewhere.
    source_root = str(Path(__file__).resolve().parents[1])
    bootstrap = "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('trio_mcp.cli',run_name='__main__')"
    args = [sys.executable, "-P", "-c", bootstrap, source_root, "wait", conv_id, "--repo", str(store.repo_root)]
    if os.name == "nt":
        return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
    return shlex.join(args)


def _add_changed_paths(data: dict, paths: list[str], total: int) -> None:
    if paths:
        data["changed_paths"] = paths[:MAX_RESULT_ITEMS]
    if total > MAX_RESULT_ITEMS:
        data["changed_paths_total"] = total


def _warnings(warnings: list[str]) -> list[str]:
    bounded = [warning[:600] for warning in warnings[:MAX_RESULT_ITEMS]]
    if len(warnings) > MAX_RESULT_ITEMS:
        bounded.append(f"{len(warnings) - MAX_RESULT_ITEMS} more warnings. See full status.")
    return bounded


def _conversation_result(store: TrioStore, conv: ConversationRecord, *, full: bool = False, row: bool = False) -> dict:
    running = conv.status in IN_PROGRESS
    summary = conv.last_summary if running or conv.error_code == ACCEPTANCE_FAILED else (
        conv.last_response.strip() or conv.last_summary
    )
    if full:
        data = conv.model_dump()
    else:
        data = {"conv_id": conv.conv_id, "status": "running" if running else conv.status}
        fields = {
            "error_code": conv.error_code,
            "error": conv.error,
            "verdict": conv.verdict,
            "summary": summary[:200 if row else 600],
            "diff_stat": conv.diff_stat[:2400] if not row and not running else "",
            "warnings": _warnings(conv.warnings + ([conv.escalation_advisory] if conv.escalation_advisory else [])),
        }
        data.update({key: value for key, value in fields.items() if value})
        if row:
            data.update(harness=conv.harness, mode=conv.mode)
        elif not running:
            _add_changed_paths(data, conv.changed_paths, len(conv.changed_paths))
    if not row:
        data["response_path"] = str(store.response_path(conv.conv_id))
        if running:
            data["wait_cmd"] = _wait_command(store, conv.conv_id)
    if not running and (conv.status in {"failed", "timeout"} or not conv.last_response.strip()):
        tail = read_log_tail(store, conv, 20)
        if tail:
            data["log_tail"] = tail if full else tail[-4000:]
    return data


def _await_result(store: TrioStore, out: RelayOutcome, wait_sec: int) -> str:
    conv = out.conversation
    if conv.status in IN_PROGRESS and wait_sec > 0:
        conv = wait_for_conversation(store, conv.conv_id, wait_sec, interval=0.2)
    return _json(_conversation_result(store, conv))


@mcp.tool()
@_handle_tool_errors
def trio_ask(
    prompt: Annotated[str, Field(description="Question or review focus.")],
    to: Harness = "codex",
    review: Annotated[str | list[str] | None, Field(description="Worker IDs or file paths to review.")] = None,
    repo_path: RepoPath = ".",
) -> str:
    """Ask a peer read-only. Use review for a PASS or REVISE verdict."""
    store = _get_store(repo_path)
    wait_sec = sync_wait_seconds(load_settings(store.repo_root))
    if review is None:
        out = ask_peer(store, prompt=prompt, to=to, background=True)
    else:
        entries = [review] if isinstance(review, str) else review
        out = review_diff(store, to=to, review=entries, focus=prompt, background=True)
    return _await_result(store, out, wait_sec)


@mcp.tool()
@_handle_tool_errors
def trio_dispatch(
    prompt: Annotated[str, Field(description="Coding task.")],
    to: Harness = "codex",
    worktree: Annotated[bool, Field(description="Isolate edits in a worktree.")] = True,
    accept_cmd: Annotated[str | list[str] | None, Field(description="Host check after edits.")] = None,
    repo_path: RepoPath = ".",
) -> str:
    """Delegate edits from the current checkout. Use wait_cmd or trio_status while it runs."""
    store = _get_store(repo_path)
    wait_sec = sync_wait_seconds(load_settings(store.repo_root))
    out = dispatch_peer(
        store, prompt=prompt, to=to, use_worktree=worktree, accept_cmd=accept_cmd,
        snapshot="working" if worktree else "head", background=True,
    )
    return _await_result(store, out, wait_sec)


@mcp.tool()
@_handle_tool_errors
def trio_reply(
    conv_id: str,
    message: Annotated[str | None, Field(description="Follow-up prompt.")] = None,
    repo_path: RepoPath = ".",
) -> str:
    """Continue in the original mode. Omit message to retry an eligible run in a fresh session."""
    store = _get_store(repo_path)
    wait_sec = sync_wait_seconds(load_settings(store.repo_root))
    if message is None:
        try:
            out = retry_peer(store, conv_id=conv_id, background=True)
        except (ValueError, RuntimeError) as exc:
            raise type(exc)(f"{exc} Pass message to continue the existing conversation.") from exc
    else:
        out = reply_peer(store, conv_id=conv_id, message=message, background=True)
    return _await_result(store, out, wait_sec)


@mcp.tool()
@_handle_tool_errors
def trio_status(
    conv_id: str | None = None,
    wait_sec: Annotated[int, Field(description="Wait up to 110 seconds.")] = 0,
    full: Annotated[bool, Field(description="Include the full response and stored diff.")] = False,
    repo_path: RepoPath = ".",
) -> str:
    """Check a conversation by ID. Omit the ID for recent conversations and available agents."""
    store = _get_store(repo_path, read_only=True)
    if conv_id:
        conv = wait_for_conversation(store, conv_id, min(wait_sec, MAX_STATUS_WAIT_SEC))
        return _json(_conversation_result(store, conv, full=full))

    settings = load_settings(store.repo_root)
    agents = []
    for harness in SUPPORTED_HARNESSES:
        installed = _find_agy_binary() if harness == "agy" else resolve_cli_command(harness, [])[1]
        efforts = " ".join(f"{mode}={run_defaults(settings, mode, harness).effort}" for mode in MODES)
        agents.append(f"{harness}: {'available' if installed else 'missing'}, web=yes, {efforts}")
    rows = [
        _conversation_result(store, refresh_worker_status(store, conv), row=True)
        for conv in store.list_conversations(limit=10)
    ]
    return _json({"conversations": rows, "agents": agents})


@mcp.tool()
@_handle_tool_errors
def trio_apply(
    conv_id: str,
    include_ignored: Annotated[list[str] | None, Field(description="Repo-relative globs for ignored outputs.")] = None,
    repo_path: RepoPath = ".",
) -> str:
    """Apply a finished worktree patch to the original checkout with conflict checks."""
    store = _get_store(repo_path)
    result = apply_worktree(store, conv_id, include_ignored=include_ignored)
    conv = store.get_conversation(conv_id)
    data = {
        "conv_id": conv_id, "status": "done" if result["ok"] else "failed",
        "response_path": str(store.response_path(conv_id)),
    }
    for key in ("error_code", "error"):
        value = result.get(key) or (getattr(conv, key) if conv.error_code == ACCEPTANCE_FAILED else None)
        if value:
            data[key] = value
    ignored = result.get("ignored", {})
    if result["ok"] or ignored:
        data["summary"] = "Applied the worker patch."
        if ignored:
            copied, identical, refused = (ignored[f"{key}_total"] for key in ("copied", "skipped_identical", "refused"))
            if copied or identical or refused:
                data["summary"] += f" Ignored outputs copied: {copied}, identical: {identical}, refused: {refused}."
        if conv.error_code == ACCEPTANCE_FAILED and data.get("error"):
            data["summary"] = f"ACCEPTANCE FAILED. {data['summary']}"
    touched = result["files_touched"]
    _add_changed_paths(data, touched + ignored.get("copied", []), len(touched) + ignored.get("copied_total", 0))
    warnings = result.get("warnings", []) + [
        f"{item['path']}: {item['reason']}" for item in ignored.get("refused", [])
    ]
    if violations := result.get("write_set_violations"):
        warnings.append(f"Affected paths: {', '.join(violations[:MAX_RESULT_ITEMS])}")
        if result.get("hint"):
            warnings.append(result["hint"])
    if warnings:
        data["warnings"] = _warnings(warnings)
    return _json(data)


def run_mcp_server() -> None:
    mcp.run(transport="stdio")
