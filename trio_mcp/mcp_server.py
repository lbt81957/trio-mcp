"""Stdio MCP server for the trio relay."""

from __future__ import annotations

import inspect
import json
import os
import re
import shlex
import sqlite3
import sys
from functools import wraps
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from urllib.request import url2pathname

from anyio import fail_after, from_thread
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import Root
from pydantic import Field

from trio_mcp.adapters.agy import find_agy_binary
from trio_mcp.adapters.process import resolve_cli_command
from trio_mcp.config import MODES, SUPPORTED_HARNESSES, load_settings, run_defaults, sync_wait_seconds
from trio_mcp.relay import (
    ACCEPTANCE_FAILED,
    RelayOutcome,
    apply_worktree,
    ask_peer,
    dispatch_peer,
    reply_peer,
    retry_eligible,
    retry_peer,
    review_diff,
)
from trio_mcp.runner import read_log_tail, refresh_worker_status, wait_for_conversation
from trio_mcp.store import IN_PROGRESS, ConversationRecord, TrioStore
from trio_mcp.workspace import canonical_repo, find_git_root as _find_git_root

mcp = MCPServer("trio-mcp")
Harness = Literal["codex", "claude", "agy"]
RepoPath = Annotated[str, Field(description="Repository path; defaults to host workspace.")]
ROOTS_TIMEOUT_SEC = 2
MAX_STATUS_WAIT_SEC = 110
MAX_RESULT_ITEMS = 30

_ERROR_CODES = {
    KeyError: "not_found",
    ValueError: "invalid_argument",
    PermissionError: "permission_denied",
    RuntimeError: "operation_failed",
    OSError: "operation_failed",
    sqlite3.Error: "operation_failed",
}


def _json(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


async def _list_host_roots(ctx: Context) -> list[Root]:
    try:
        session = ctx.request_context.session
        capabilities = session.client_capabilities
        if capabilities is not None and capabilities.roots is not None:
            with fail_after(ROOTS_TIMEOUT_SEC):
                return (await session.list_roots()).roots
    except Exception:
        # Roots are optional, including when the host advertises them but does not answer.
        pass
    return []


def _host_repo(ctx: Context) -> Path | None:
    # MCPServer runs synchronous tools on AnyIO worker threads.
    repos = set()
    try:
        roots = from_thread.run(_list_host_roots, ctx)
    except Exception:
        roots = []
    for root in roots:
        try:
            uri = urlsplit(str(root.uri))
            if uri.scheme != "file":
                continue
            uri_path = uri.path
            if uri.netloc and uri.netloc.lower() != "localhost":
                if os.name != "nt":
                    continue
                uri_path = f"//{uri.netloc}{uri_path}"
            path = Path(url2pathname(uri_path))
            if path.is_absolute():
                repo = _find_git_root(path.parent if path.is_file() else path)
                if repo is not None:
                    repos.add(repo.resolve())
        except (OSError, ValueError):
            continue
    if len(repos) > 1:
        detected = ", ".join(str(repo) for repo in sorted(repos))
        raise ValueError(f"Host returned multiple repositories: {detected}. Pass repo_path explicitly.")
    return next(iter(repos), None)


def _resolve_repo(repo_path: str, ctx: Context | None) -> Path:
    if repo_path == ".":
        if ctx is not None and (host_repo := _host_repo(ctx)) is not None:
            return host_repo
        default_repo = os.environ.get("TRIO_DEFAULT_REPO")
        if default_repo:
            path = Path(default_repo).resolve()
            if not path.is_dir():
                raise ValueError(f"TRIO_DEFAULT_REPO is not an existing directory: {path}")
            return canonical_repo(path)
        if (root := _find_git_root(Path.cwd())) is not None:
            return root
        raise ValueError("No repository root found. Pass repo_path explicitly or set TRIO_DEFAULT_REPO.")
    path = Path(repo_path).resolve()
    if not path.is_dir():
        raise ValueError(f"Repository directory does not exist: {path}")
    return canonical_repo(path)


def _repo_tool(tool):
    signature = inspect.signature(tool)

    @wraps(tool)
    def wrapped(*args, **kwargs):
        kwargs = signature.bind(*args, **kwargs).arguments
        repo_path = kwargs.get("repo_path", ".")
        ctx = kwargs.pop("ctx", None)
        repo = Path(repo_path).absolute()
        try:
            repo = _resolve_repo(repo_path, ctx)
            kwargs["repo_path"] = str(repo)
            if "ctx" in signature.parameters:
                kwargs["ctx"] = ctx
            data = tool(**kwargs)
        except tuple(_ERROR_CODES) as exc:
            code = next(code for kind, code in _ERROR_CODES.items() if isinstance(exc, kind))
            error = str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)
            data = {"status": "failed", "error_code": code, "error": error}
            if conv_id := kwargs.get("conv_id"):
                data["conv_id"] = conv_id
        return _json({"repo": str(repo), **data})

    return mcp.tool(structured_output=False)(wrapped)


def _get_store(repo_path: str, *, read_only: bool = False) -> TrioStore:
    root = Path(repo_path)
    if not root.is_dir():
        raise ValueError(f"Repository directory does not exist: {root}")
    return TrioStore(root, read_only=read_only)


def _command_str(args: list[str]) -> str:
    if os.name != "nt":
        return shlex.join(args)
    # Commands on Windows are PowerShell syntax. Single quotes preserve literal paths.
    quoted = [
        arg if re.fullmatch(r"[A-Za-z0-9_./:-]+", arg) else "'" + arg.replace("'", "''") + "'"
        for arg in args
    ]
    return ("& " if quoted[0] != args[0] else "") + " ".join(quoted)


def _conversation_command(store: TrioStore, conv_id: str, *, cancel: bool = False) -> str:
    launcher = Path(__file__).resolve().parents[1] / "trio_wait.py"
    args = [Path(sys.executable).as_posix(), launcher.as_posix()]
    return _command_str([*args, *(["--cancel"] if cancel else []), conv_id, "--repo", store.repo_root.as_posix()])


def _wait_command(store: TrioStore, conv_id: str) -> str:
    return _conversation_command(store, conv_id)


def _cancel_command(store: TrioStore, conv_id: str) -> str:
    return _conversation_command(store, conv_id, cancel=True)


def _add_changed_paths(data: dict, paths: list[str], total: int) -> None:
    if paths:
        data["changed_paths"] = paths[:MAX_RESULT_ITEMS]
    if total > MAX_RESULT_ITEMS:
        data["changed_paths_total"] = total


def _warnings(warnings: list[str]) -> list[str]:
    bounded = [warning[:600] for warning in warnings[:MAX_RESULT_ITEMS]]
    if len(warnings) > MAX_RESULT_ITEMS:
        bounded.append(f"{len(warnings) - MAX_RESULT_ITEMS} more warnings. See trio status --json.")
    return bounded


def _conversation_result(store: TrioStore, conv: ConversationRecord, *, full: bool = False, row: bool = False) -> dict:
    running = conv.status in IN_PROGRESS
    summary = conv.last_summary if running or conv.error_code == ACCEPTANCE_FAILED else (
        conv.last_response.strip() or conv.last_summary
    )
    if conv.error_code == ACCEPTANCE_FAILED and not summary.startswith("ACCEPTANCE FAILED"):
        summary = f"ACCEPTANCE FAILED. {summary}"
    data = {"conv_id": conv.conv_id, "status": "running" if running and not full else conv.status}
    if row:
        data.update(harness=conv.harness, mode=conv.mode, summary=summary[:200])
        data.update({key: value for key in ("error_code", "verdict") if (value := getattr(conv, key))})
        return data
    if running:
        summary = (
            f"Still running ({conv.harness}). Run wait_cmd in a background shell or call "
            "trio_status(wait_sec=45) before ending your turn."
        )
        if conv.status == "queued" and conv.snapshot and not conv.worktree_path:
            summary = f"Preparing worktree and {conv.snapshot} snapshot. {summary}"
    summary_limit = 600 if full else 1500
    if not full and (len(summary) > summary_limit or (not running and len(conv.diff_stat) > 2400)):
        data["truncated"] = True
        if len(conv.last_response) > summary_limit:
            data["response_chars"] = len(conv.last_response)
    fields = {
        "error_code": conv.error_code, "error": conv.error, "verdict": conv.verdict,
        "summary": summary[:summary_limit],
        "diff_stat": conv.diff_stat if full else conv.diff_stat[:2400] if not running else "",
        "warnings": _warnings(conv.warnings),
    }
    if full:
        fields.update({key: getattr(conv, key) for key in (
            "harness", "mode", "cwd", "worktree_path", "branch_name", "turn_count",
            "last_response", "diff_excerpt", "updated_at",
        )})
        if conv.acceptance is not None:
            fields["acceptance"] = conv.acceptance.model_dump()
    data.update({key: value for key, value in fields.items() if value})
    if full or not running:
        _add_changed_paths(data, conv.changed_paths, len(conv.changed_paths))
    data["response_path"] = str(store.response_path(conv.conv_id))
    if running:
        data.update(wait_cmd=_wait_command(store, conv.conv_id), cancel_cmd=_cancel_command(store, conv.conv_id))
        data["command_shell"] = "powershell" if os.name == "nt" else "sh"
    else:
        if (
            conv.mode == "dispatch" and conv.worktree_path and not conv.applied_at
            and conv.status == "done" and conv.error_code is None and conv.diff_status == "changed"
        ):
            data["next"] = "trio_apply"
        if conv.resumable:
            data["resumable"] = True
        if retry_eligible(store, conv):
            data["retryable"] = True
    clean_success = conv.status == "done" and conv.last_response.strip() and conv.error_code is None
    if (full and not clean_success) or (not running and (conv.status in {"failed", "timeout"} or not conv.last_response.strip())):
        tail = read_log_tail(store, conv, 20)
        if tail:
            data["log_tail"] = "\n".join(tail.splitlines()[-20:])[-4000:]
    return data


def _progress_tick(ctx: Context | None, wait_sec: float):
    def on_tick(conv: ConversationRecord, elapsed: float) -> None:
        try:
            meta = ctx.request_context.meta if ctx is not None else None
            if isinstance(meta, dict):
                token = meta.get("progress_token", meta.get("progressToken"))
            else:
                token = getattr(meta, "progressToken", None)
            if token is not None:
                from_thread.run(ctx.report_progress, round(elapsed, 1), float(wait_sec), f"{conv.harness} {conv.status}")
        except Exception:
            # Progress is optional, including when a host has no live request or token.
            pass

    return on_tick


def _await_result(store: TrioStore, out: RelayOutcome, wait_sec: int, ctx: Context | None = None) -> dict:
    conv = out.conversation
    if conv.status in IN_PROGRESS and wait_sec > 0:
        conv = wait_for_conversation(store, conv.conv_id, wait_sec, interval=0.2, on_tick=_progress_tick(ctx, wait_sec))
    return _conversation_result(store, conv)


@_repo_tool
def trio_ask(
    prompt: Annotated[str, Field(description="Question or review focus.")],
    to: Harness = "codex",
    review: Annotated[str | list[str] | None, Field(description="Worker IDs, file paths, or [] for repo diff.")] = None,
    repo_path: RepoPath = ".",
    *,
    ctx: Context | None = None,
) -> dict:
    """Ask a peer read-only; review for PASS/REVISE. If status is running, run wait_cmd in a background shell or poll trio_status."""
    store = _get_store(repo_path)
    wait_sec = sync_wait_seconds(load_settings(store.repo_root))
    if review is None:
        out = ask_peer(store, prompt=prompt, to=to, background=True)
    else:
        entries = [review] if isinstance(review, str) else review
        out = review_diff(store, to=to, review=entries, focus=prompt, background=True)
    return _await_result(store, out, wait_sec, ctx)


@_repo_tool
def trio_dispatch(
    prompt: Annotated[str, Field(description="Coding task.")],
    to: Harness = "codex",
    worktree: Annotated[bool, Field(description="Isolate edits in a worktree.")] = True,
    accept_cmd: Annotated[str | list[str] | None, Field(description="Host check after edits.")] = None,
    repo_path: RepoPath = ".",
    *,
    ctx: Context | None = None,
) -> dict:
    """Delegate edits from the current checkout. If status is running, run wait_cmd in a background shell or poll trio_status."""
    store = _get_store(repo_path)
    wait_sec = sync_wait_seconds(load_settings(store.repo_root))
    out = dispatch_peer(
        store, prompt=prompt, to=to, use_worktree=worktree, accept_cmd=accept_cmd,
        snapshot="working" if worktree else "head", background=True,
    )
    return _await_result(store, out, wait_sec, ctx)


@_repo_tool
def trio_reply(
    conv_id: str,
    message: Annotated[str | None, Field(description="Follow-up prompt.")] = None,
    repo_path: RepoPath = ".",
    *,
    ctx: Context | None = None,
) -> dict:
    """Continue; omit message to retry in a fresh session. If status is running, run wait_cmd in a background shell or poll trio_status."""
    store = _get_store(repo_path)
    wait_sec = sync_wait_seconds(load_settings(store.repo_root))
    if message is None:
        try:
            out = retry_peer(store, conv_id=conv_id, background=True)
        except (ValueError, RuntimeError) as exc:
            raise type(exc)(f"{exc} Pass message to continue the existing conversation.") from exc
    else:
        out = reply_peer(store, conv_id=conv_id, message=message, background=True)
    return _await_result(store, out, wait_sec, ctx)


@_repo_tool
def trio_status(
    conv_id: str | None = None,
    wait_sec: Annotated[int, Field(description="Wait up to 110 seconds.")] = 0,
    full: Annotated[bool, Field(description="Include the full response and stored diff.")] = False,
    repo_path: RepoPath = ".",
    *,
    ctx: Context | None = None,
) -> dict:
    """Check a conversation by ID. Omit the ID for recent conversations and available agents."""
    store = _get_store(repo_path, read_only=True)
    if conv_id:
        wait_sec = min(wait_sec, MAX_STATUS_WAIT_SEC)
        conv = wait_for_conversation(store, conv_id, wait_sec, on_tick=_progress_tick(ctx, wait_sec))
        return _conversation_result(store, conv, full=full)

    settings = load_settings(store.repo_root)
    agents = []
    for harness in SUPPORTED_HARNESSES:
        installed = find_agy_binary() if harness == "agy" else resolve_cli_command(harness, [])[1]
        efforts = " ".join(f"{mode}={run_defaults(settings, mode, harness).effort or 'default'}" for mode in MODES)
        isolation = " (ask runs in isolated scratch dir)" if harness == "agy" else ""
        agents.append(f"{harness}: {'available' if installed else 'missing'}{isolation}, {efforts}")
    rows = [
        _conversation_result(store, refresh_worker_status(store, conv), row=True)
        for conv in store.list_conversations(limit=10)
    ]
    return {"conversations": rows, "agents": agents}


@_repo_tool
def trio_apply(
    conv_id: str,
    include_ignored: Annotated[list[str] | None, Field(description="Repo-relative globs for ignored outputs.")] = None,
    repo_path: RepoPath = ".",
    *,
    ctx: Context | None = None,
) -> dict:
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
    if violations := result.get("unsafe_paths"):
        warnings.append(f"Affected paths: {', '.join(violations[:MAX_RESULT_ITEMS])}")
        if result.get("hint"):
            warnings.append(result["hint"])
    if warnings:
        data["warnings"] = _warnings(warnings)
    return data


def run_mcp_server() -> None:
    mcp.run(transport="stdio")
