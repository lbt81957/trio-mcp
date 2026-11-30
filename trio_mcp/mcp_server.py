"""Stdio MCP server bridging Claude Code, Codex, and Antigravity (agy) CLIs."""

from __future__ import annotations

import json
from functools import wraps
from pathlib import Path
from typing import Literal, Optional

from mcp.server.mcpserver import MCPServer

from trio_mcp.config import load_roles
from trio_mcp.relay import (
    ask_peer,
    cleanup_worktree,
    dispatch_peer,
    refresh_worker_status,
    reply_peer,
    review_diff,
)
from trio_mcp.store import TrioStore

mcp = MCPServer("trio-mcp")
Role = Literal["strategist", "architect", "reviewer", "coder"]
Harness = Literal["claude", "codex", "agy"]

_ERRORS = {
    ValueError: ("invalid_argument", "Check the arguments, repository path, and role configuration."),
    KeyError: ("not_found", "Use trio_status with the same repo_path to find a valid conversation ID."),
    PermissionError: ("permission_denied", "Check repository access. For Windows write tasks, use Codex."),
    RuntimeError: ("operation_failed", "Check the error and repository state. For a worker, use trio_status."),
}


def _handle_tool_errors(tool):
    @wraps(tool)
    def wrapped(*args, **kwargs):
        try:
            return tool(*args, **kwargs)
        except tuple(_ERRORS) as exc:
            code, hint = next(details for kind, details in _ERRORS.items() if isinstance(exc, kind))
            error = str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)
            return json.dumps({"ok": False, "error_code": code, "error": error, "hint": hint}, ensure_ascii=False)

    return wrapped


def _repo_root(repo_path: str) -> Path:
    root = Path(repo_path).resolve()
    if not root.is_dir():
        raise ValueError(f"Repository directory does not exist: {root}")
    return root


def _get_store(repo_path: str) -> TrioStore:
    store = TrioStore(_repo_root(repo_path))
    store.init_workspace()
    return store


@mcp.tool()
@_handle_tool_errors
def trio_roles(repo_path: str = ".") -> str:
    """List active role presets after merging user and repository TOML overrides.

    This is a quick configuration lookup. Use trio_status for conversations.
    Pass an absolute repo_path, then select a preset for trio_ask, trio_dispatch or trio_review.
    """
    roles = load_roles(_repo_root(repo_path))
    return json.dumps({"roles": {name: cfg.model_dump() for name, cfg in roles.items()}}, ensure_ascii=False, indent=2)


@mcp.tool()
@_handle_tool_errors
def trio_ask(
    prompt: str,
    role: Role = "strategist",
    to: Optional[Harness] = None,
    repo_path: str = ".",
    effort: Optional[str] = None,
    clean_context: Optional[bool] = None,
) -> str:
    """Ask a peer for read-only advice, design input, or technical verification.

    Role routing: strategist -> agy/Gemini (empty dir, zero codebase bias); architect -> claude;
    reviewer -> codex. Waits for the peer and returns its response and conv_id; use trio_reply
    to continue. For edits or coding tasks, use trio_dispatch. Pass an absolute repo_path.
    """
    store = _get_store(repo_path)
    out = ask_peer(
        store,
        prompt=prompt,
        to=to,
        role=role,
        effort=effort,
        clean_context=clean_context,
    )
    return json.dumps(
        {
            "conv_id": out.conversation.conv_id,
            "harness": out.conversation.harness,
            "role": out.conversation.role,
            "clean_context": out.conversation.clean_context,
            "remote_session_id": out.conversation.remote_session_id,
            "ok": out.turn.ok if out.turn else False,
            "response": out.turn.response_text if out.turn else "",
            "error": out.turn.raw_error if out.turn else out.conversation.error,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
@_handle_tool_errors
def trio_reply(
    conv_id: str,
    message: str,
    repo_path: str = ".",
    effort: Optional[str] = None,
) -> str:
    """Continue an existing peer session by conv_id and wait for its response.

    For a running worker, poll trio_status until it finishes. Use trio_ask or trio_dispatch
    for a new session. Pass the same absolute repo_path used to start the session.
    """
    store = _get_store(repo_path)
    out = reply_peer(store, conv_id=conv_id, message=message, effort=effort)
    return json.dumps(
        {
            "conv_id": out.conversation.conv_id,
            "harness": out.conversation.harness,
            "turn_count": out.conversation.turn_count,
            "ok": out.turn.ok if out.turn else False,
            "response": out.turn.response_text if out.turn else "",
            "diff_stat": out.diff_stat,
            "diff_excerpt": out.diff_excerpt,
            "error": out.turn.raw_error if out.turn else out.conversation.error,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
@_handle_tool_errors
def trio_dispatch(
    prompt: str,
    role: Role = "coder",
    to: Optional[Harness] = None,
    repo_path: str = ".",
    worktree: bool = True,
    effort: Optional[str] = None,
    background: bool = True,
) -> str:
    """Delegate coding and testing to a worker in an isolated Git worktree.

    Default role="coder" routes to Codex (`codex` in a `workspace-write` sandbox on branch
    `trio/<id>`). Returns a conv_id and worktree path once launched; poll trio_status with that
    conv_id. Set background=False only for short tasks that fit your host's tool timeout.
    Use trio_ask for read-only advice. Pass an absolute repo_path.
    """
    store = _get_store(repo_path)
    out = dispatch_peer(
        store,
        prompt=prompt,
        to=to,
        role=role,
        use_worktree=worktree,
        effort=effort,
        background=background,
    )
    return json.dumps(
        {
            "conv_id": out.conversation.conv_id,
            "harness": out.conversation.harness,
            "role": out.conversation.role,
            "status": out.conversation.status,
            "pid": out.conversation.pid,
            "worktree_path": out.conversation.worktree_path,
            "branch_name": out.conversation.branch_name,
            "ok": (out.turn.ok if out.turn else out.conversation.status in {"running", "active"}),
            "response": out.turn.response_text if out.turn else "",
            "diff_stat": out.diff_stat,
            "diff_excerpt": out.diff_excerpt,
            "error": out.turn.raw_error if out.turn else out.conversation.error,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
@_handle_tool_errors
def trio_review(
    repo_path: str = ".",
    target_conv_id: Optional[str] = None,
    focus: Optional[str] = None,
    role: Role = "reviewer",
    to: Optional[Harness] = None,
    effort: Optional[str] = None,
) -> str:
    """Get an independent zero-context code review of repository changes or a worker's worktree diff.

    Default role="reviewer" routes to Codex at `high` effort and returns PASS or REVISE. Address
    concrete findings and pass the same target_conv_id for the next round. Use trio_status to
    check an unfinished worker. Pass an absolute repo_path and use trio_dispatch for edits.
    """
    store = _get_store(repo_path)
    out = review_diff(
        store,
        to=to,
        role=role,
        target_conv_id=target_conv_id,
        focus=focus,
        effort=effort,
    )
    return json.dumps(
        {
            "conv_id": out.conversation.conv_id,
            "harness": out.conversation.harness,
            "verdict": out.verdict,
            "revise_count": out.revise_count,
            "escalation_advisory": out.escalation_advisory,
            "ok": out.turn.ok if out.turn else (out.verdict == "PASS"),
            "response": out.conversation.last_response,
            "diff_stat": out.diff_stat,
            "error": out.conversation.error,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
@_handle_tool_errors
def trio_status(
    conv_id: Optional[str] = None,
    repo_path: str = ".",
    limit: int = 15,
) -> str:
    """Check worker progress or retrieve a conversation's response and diff by conv_id.

    This is a quick lookup. Omit conv_id to list recent summaries. Poll while a worker is
    running and use trio_reply for follow-up once a session is ready. Pass an absolute repo_path.
    """
    store = _get_store(repo_path)
    if conv_id:
        conv = refresh_worker_status(store, store.get_conversation(conv_id))
        return conv.model_dump_json(indent=2)
    convs = [
        refresh_worker_status(store, conv).model_dump(exclude={"last_response", "diff_stat", "diff_excerpt"})
        for conv in store.list_conversations(limit=limit)
    ]
    return json.dumps({"conversations": convs}, ensure_ascii=False, indent=2)


@mcp.tool()
@_handle_tool_errors
def trio_cleanup(
    conv_id: str,
    repo_path: str = ".",
    delete_branch: bool = True,
    force: bool = False,
) -> str:
    """Remove a finished worker's Git worktree and optionally its branch.

    Returns whether cleanup succeeded and reports dirty files or commits ahead of the
    dispatch base. Preserve any changes you need before passing force=True. Use trio_status
    for a running worker. Pass the original absolute repo_path.
    """
    store = _get_store(repo_path)
    res = cleanup_worktree(store, conv_id, delete_branch=delete_branch, force=force)
    return json.dumps(res, ensure_ascii=False, indent=2)


def run_mcp_server() -> None:
    mcp.run(transport="stdio")
