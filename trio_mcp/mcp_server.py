"""Stdio MCP server bridging Claude Code, Codex, and Antigravity (agy) CLIs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from mcp.server.mcpserver import MCPServer

from trio_mcp.relay import (
    ask_peer,
    cleanup_worktree,
    dispatch_peer,
    reply_peer,
    review_diff,
)
from trio_mcp.store import TrioStore

mcp = MCPServer("trio-mcp")


def _get_store(repo_path: str) -> TrioStore:
    store = TrioStore(Path(repo_path))
    store.init_workspace()
    return store


@mcp.tool()
def trio_ask(
    prompt: str,
    role: str = "strategist",
    to: Optional[str] = None,
    repo_path: str = ".",
    effort: Optional[str] = None,
    clean_context: Optional[bool] = None,
) -> str:
    """Consult a peer AI harness read-only and return a resumable conv_id.

    Role routing defaults:
    - role="strategist" -> agy (Gemini, empty scratch dir by default for zero codebase bias on strategy/copy/brainstorming)
    - role="architect" -> claude (framework design, UX/aesthetics, cross-file critique)
    - role="reviewer" -> codex (high-effort read-only technical verification)
    Or pass explicit `to` ("agy" | "codex" | "claude").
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
def trio_reply(
    conv_id: str,
    message: str,
    repo_path: str = ".",
    effort: Optional[str] = None,
) -> str:
    """Continue a lossless multi-turn conversation or isolated worker follow-up by conv_id."""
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
def trio_dispatch(
    prompt: str,
    role: str = "coder",
    to: Optional[str] = None,
    repo_path: str = ".",
    worktree: bool = True,
    effort: Optional[str] = None,
    background: bool = False,
) -> str:
    """Delegate heavy coding/testing to an isolated git worktree (defaults to Codex xhigh + Windows write sandbox).

    Set background=True for long tasks (>3 min) to return a wrk_id immediately, then poll via trio_status(conv_id=wrk_id).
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
            "ok": (out.turn.ok if out.turn else out.conversation.status == "running"),
            "response": out.turn.response_text if out.turn else "",
            "diff_stat": out.diff_stat,
            "diff_excerpt": out.diff_excerpt,
            "error": out.turn.raw_error if out.turn else out.conversation.error,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def trio_review(
    repo_path: str = ".",
    target_conv_id: Optional[str] = None,
    focus: Optional[str] = None,
    role: str = "reviewer",
    to: Optional[str] = None,
    effort: Optional[str] = None,
) -> str:
    """Run an independent, zero-context read-only code review over repo HEAD diff or a worker conv_id's diff.

    Defaults to Codex at `high` effort (calibrated for concrete bugs/regressions). Returns PASS or REVISE and warns at >=2 REVISE rounds.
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
def trio_status(
    conv_id: Optional[str] = None,
    repo_path: str = ".",
    limit: int = 15,
) -> str:
    """Inspect a specific conversation/background job (full response + diff) or list recent relay records."""
    store = _get_store(repo_path)
    if conv_id:
        conv = store.get_conversation(conv_id)
        return conv.model_dump_json(indent=2)
    convs = [c.model_dump() for c in store.list_conversations(limit=limit)]
    return json.dumps({"conversations": convs}, ensure_ascii=False, indent=2)


@mcp.tool()
def trio_cleanup(
    conv_id: str,
    repo_path: str = ".",
    delete_branch: bool = True,
) -> str:
    """Remove a temporary dispatch git worktree (and optionally its branch) after merging or discarding."""
    store = _get_store(repo_path)
    res = cleanup_worktree(store, conv_id, delete_branch=delete_branch)
    return json.dumps(res, ensure_ascii=False, indent=2)


def run_mcp_server() -> None:
    mcp.run(transport="stdio")
