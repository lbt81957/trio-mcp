"""Stdio MCP server for the trio relay."""

from __future__ import annotations

import inspect
import json
import os
from functools import wraps
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from urllib.request import url2pathname

from anyio import fail_after, from_thread
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.tools import Tool
from mcp.types import Root
from pydantic import Field

from trio_mcp.adapters.agy import find_agy_binary
from trio_mcp.adapters.process import resolve_cli_command
from trio_mcp.config import (
    DEFAULT_PREFERENCES, MAX_STATUS_WAIT_SEC, Peer, dispatch_wait_seconds, load_settings, preference_path,
    role_profiles, sync_wait_seconds,
)
from trio_mcp.formatting import (
    MAX_RESULT_ITEMS, TOOL_ERRORS, add_changed_paths, compact_warnings, conversation_result,
    exception_result, read_results, response_result,
)
from trio_mcp.relay import (
    ACCEPTANCE_FAILED,
    RelayOutcome,
    apply_worktree,
    ask_peer,
    dispatch_peer,
    reply_peer,
    retry_peer,
    review_diff,
)
from trio_mcp.runner import refresh_worker_status, wait_for_conversation
from trio_mcp.store import IN_PROGRESS, ConversationRecord, TrioStore
from trio_mcp.workspace import canonical_repo, find_git_root as _find_git_root

_tools: list[Tool] = []
RepoPath = Annotated[str, Field(description="Default: host workspace.")]
ROOTS_TIMEOUT_SEC = 2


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
        except TOOL_ERRORS as exc:
            data = exception_result(exc, kwargs.get("conv_id"))
        if kwargs.get("response_only") and "last_response" in data:
            return _json(data)
        if repo_path != "." or kwargs.get("full") or data.get("status") in {"failed", "timeout"} or data.get("error_code"):
            data["repo"] = str(repo)
        return _json(data)

    # The SDK normally drops unknown keys before the function sees them. Enforce
    # the same closed schema for direct tool calls and the transport.
    registered = Tool.from_function(wrapped, structured_output=False)
    model = registered.fn_metadata.arg_model
    model.model_config.update(extra="forbid", strict=True)
    model.model_rebuild(force=True)
    schema = model.model_json_schema(by_alias=True)
    for field in (schema, *schema["properties"].values()):
        field.pop("title", None)
    registered.parameters = schema
    _tools.append(registered)
    return wrapped


def _get_store(repo_path: str, *, read_only: bool = False) -> TrioStore:
    root = Path(repo_path)
    if not root.is_dir():
        raise ValueError(f"Repository directory does not exist: {root}")
    return TrioStore(root, read_only=read_only)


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
    return conversation_result(store, conv)


@_repo_tool
def trio_ask(
    prompt: str,
    task: Literal["design", "technical", "review", "second_opinion"] = "technical",
    targets: str | list[str] | None = None,
    repo_path: RepoPath = ".",
    *,
    to: Peer | None = None,
    ctx: Context | None = None,
) -> dict:
    """Ask a peer read-only. Pass files for context. task=review accepts worker IDs or defaults to the repo diff."""
    store = _get_store(repo_path)
    wait_sec = sync_wait_seconds(load_settings(store.repo_root))
    if task == "review":
        entries = [targets] if isinstance(targets, str) else targets
        out = review_diff(store, peer=to, review=entries, focus=prompt, background=True)
    else:
        out = ask_peer(store, peer=to, role=task, prompt=prompt, targets=targets, background=True)
    return _await_result(store, out, wait_sec, ctx)


@_repo_tool
def trio_dispatch(
    prompt: str,
    worktree: bool = True,
    accept_cmd: str | list[str] | None = None,
    design_doc: str | None = None,
    repo_path: RepoPath = ".",
    *,
    to: Peer | None = None,
    ctx: Context | None = None,
) -> dict:
    """Start edits in background with an optional check. design_doc saves a design to a worktree file (opt-in)."""
    store = _get_store(repo_path)
    wait_sec = dispatch_wait_seconds(load_settings(store.repo_root))
    out = dispatch_peer(
        store, peer=to, prompt=prompt, use_worktree=worktree, accept_cmd=accept_cmd, design_doc=design_doc,
        snapshot="working" if worktree else "head", background=True,
    )
    return _await_result(store, out, wait_sec, ctx)


@_repo_tool
def trio_reply(
    conv_id: str,
    message: str | None = None,
    repo_path: RepoPath = ".",
    *,
    ctx: Context | None = None,
) -> dict:
    """Continue in background. Omit message to retry in a fresh session."""
    store = _get_store(repo_path)
    settings = load_settings(store.repo_root)
    mode = store.get_conversation(conv_id).mode
    wait_sec = dispatch_wait_seconds(settings) if mode == "dispatch" else sync_wait_seconds(settings)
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
    conv_id: str | list[str] | None = None,
    wait_sec: int = 0,
    full: bool = False,
    response_only: bool = False,
    repo_path: RepoPath = ".",
    *,
    ctx: Context | None = None,
) -> dict:
    """Check one ID or a list now. Omit for roles and recent runs. full adds diagnostics, response_only reads answers. Positive wait_sec blocks one ID."""
    if full and response_only:
        raise ValueError("full and response_only are mutually exclusive.")
    if response_only and conv_id is None:
        raise ValueError("response_only requires conv_id.")
    store = _get_store(repo_path, read_only=True)
    if isinstance(conv_id, list):
        if wait_sec > 0:
            raise ValueError("Batch status is immediate. Omit wait_sec or specify a single ID.")
        return {"results": read_results(store, conv_id, full=full, response_only=response_only)}
    if conv_id is not None and not conv_id.strip():
        raise ValueError("Supply a non-empty conversation ID.")
    if conv_id:
        wait_sec = min(max(wait_sec, 0), MAX_STATUS_WAIT_SEC)
        if not wait_sec:
            return read_results(store, [conv_id], full=full, response_only=response_only)[0]
        conv = wait_for_conversation(
            store, conv_id, wait_sec, on_tick=_progress_tick(ctx, wait_sec), response_only=response_only,
        )
        return response_result(conv) if response_only else conversation_result(store, conv, full=full)

    roles = role_profiles(load_settings(store.repo_root))
    installed = {
        backend: bool(find_agy_binary() if backend == "agy" else resolve_cli_command(backend, [])[1])
        for backend in {profile["backend"] for profile in roles.values()}
    }
    for profile in roles.values():
        profile["available"] = installed[profile["backend"]]
    rows = [
        conversation_result(store, refresh_worker_status(store, conv), row=True)
        for conv in store.list_conversations(limit=10)
    ]
    return {"conversations": rows, "roles": roles}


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
    add_changed_paths(data, touched + ignored.get("copied", []), len(touched) + ignored.get("copied_total", 0))
    warnings = result.get("warnings", []) + [
        f"{item['path']}: {item['reason']}" for item in ignored.get("refused", [])
    ]
    if violations := result.get("unsafe_paths"):
        warnings.append(f"Affected paths: {', '.join(violations[:MAX_RESULT_ITEMS])}")
        if result.get("hint"):
            warnings.append(result["hint"])
    if warnings:
        data["warnings"] = compact_warnings(warnings)
    return data


# Keep personal notes out of the MCP handshake, which can also reach child clients.
mcp = MCPServer("trio-mcp", tools=_tools, instructions=(
    "Use the peer the user names. Otherwise choose 'to' using this guidance.\n"
    + ("Read local preferences with 'trio preferences' once before delegating."
       if preference_path().is_file() else DEFAULT_PREFERENCES)
))


def run_mcp_server() -> None:
    mcp.run(transport="stdio")
