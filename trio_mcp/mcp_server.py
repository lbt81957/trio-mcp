"""Stdio MCP server bridging Claude Code, Codex, and Antigravity (agy) CLIs."""

from __future__ import annotations

import json
import shlex
import sys
from functools import wraps
from pathlib import Path
from typing import Literal, Optional

from mcp.server.mcpserver import MCPServer

from trio_mcp.config import bool_default, load_roles, repo_settings, setting_section
from trio_mcp.housekeeping import collect_garbage
from trio_mcp.relay import (
    ACCEPTANCE_FAILED,
    apply_worktree,
    ask_peer,
    cleanup_worktree,
    dispatch_peer,
    read_log_tail,
    refresh_worker_status,
    reply_peer,
    retry_peer,
    review_diff,
    wait_for_conversation,
)
from trio_mcp.store import IN_PROGRESS, ConversationRecord, TrioStore

mcp = MCPServer("trio-mcp")
Role = Literal["strategist", "architect", "reviewer", "coder"]
Harness = Literal["claude", "codex", "agy"]
MAX_STATUS_WAIT_SEC = 110
MAX_RESULT_ITEMS = 30

_HARNESS_WEB = {
    "agy": {"web": True, "web_detail": "Built-in search and URL reads, subject to Antigravity permissions."},
    "claude": {
        "web": True, "web_detail": "WebFetch and WebSearch when available in Claude Code. Excluded in blocks mode.",
    },
    "codex": {"web": True, "web_detail": "Built-in search, cached by default and configurable via web_search."},
}

_ERRORS = {
    ValueError: ("invalid_argument", "Check the arguments, repository path, and role configuration."),
    KeyError: ("not_found", "Use trio_status with the same repo_path to find a valid conversation ID."),
    PermissionError: ("permission_denied", "Check repository access and the harness's Windows write permissions."),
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


def _cap_result_lists(data: dict, conv: ConversationRecord) -> dict:
    for field in ("changed_paths", "write_set_violations", "pending_ignored_paths", "warnings"):
        if field in data and len(data[field]) > MAX_RESULT_ITEMS:
            data[f"{field}_total"] = len(data[field])
            data[field] = data[field][:MAX_RESULT_ITEMS]
    violations = conv.write_set_violations
    if len(violations) > MAX_RESULT_ITEMS and "warnings" in data:
        prefix = "Write-set violations: "
        summary = f"{prefix}{', '.join(violations[:MAX_RESULT_ITEMS])} and {len(violations) - MAX_RESULT_ITEMS} more"
        data["warnings"] = [summary if warning.startswith(prefix) else warning for warning in data["warnings"]]
    return data


def _execution_fields(out) -> dict:
    conv = out.conversation
    return _cap_result_lists({
        "status": conv.status,
        "resumable": conv.resumable,
        "ok": conv.status in IN_PROGRESS or (conv.status == "done" and conv.error_code != ACCEPTANCE_FAILED),
        "response": conv.last_response if conv.status not in IN_PROGRESS else "",
        "error": conv.error,
        "error_code": conv.error_code,
        **({
            "diff_status": conv.diff_status, "changed_paths": conv.changed_paths,
            "write_set_violations": conv.write_set_violations, "warnings": conv.warnings,
        } if conv.mode == "dispatch" else {}),
    }, conv)


def _wait_command(store: TrioStore, conv_id: str) -> str:
    # Use the server's own checkout even when the interpreter has an editable install elsewhere.
    source_root = Path(__file__).resolve().parents[1].as_posix()
    command = shlex.join([
        Path(sys.executable).absolute().as_posix(), "-P", "-m", "trio_mcp.cli",
        "wait", conv_id, "--repo", store.repo_root.as_posix(),
    ])
    return f"PYTHONPATH={shlex.quote(source_root)} {command}"


@mcp.tool()
@_handle_tool_errors
def trio_roles(repo_path: str = ".") -> str:
    """List active role presets and harness web capabilities.

    Web support describes standard consultation. Host permissions may restrict access.
    Pass an absolute repo_path, then select a preset for trio_ask, trio_dispatch or trio_review.
    """
    roles = load_roles(_repo_root(repo_path))
    presets = {
        name: {**cfg.model_dump(), "web": _HARNESS_WEB.get(cfg.harness, {}).get("web", False)}
        for name, cfg in roles.items()
    }
    return json.dumps({"roles": presets, "harnesses": _HARNESS_WEB}, ensure_ascii=False, indent=2)


@mcp.tool()
@_handle_tool_errors
def trio_ask(
    prompt: str,
    role: Role = "strategist",
    to: Optional[Harness] = None,
    repo_path: str = ".",
    effort: Optional[str] = None,
    clean_context: Optional[bool] = None,
    background: bool = False,
    timeout_sec: Optional[int] = None,
) -> str:
    """Ask a peer for read-only advice, design input, or technical verification.

    Role routing: strategist -> agy/Gemini (empty dir, zero codebase bias); architect -> claude;
    reviewer -> codex. Set background=True to get a conv_id immediately and check trio_status
    for the response. Use trio_reply to continue. Pass an absolute repo_path.
    """
    store = _get_store(repo_path)
    out = ask_peer(
        store,
        prompt=prompt,
        to=to,
        role=role,
        effort=effort,
        clean_context=clean_context,
        background=background,
        timeout_sec=timeout_sec,
    )
    return json.dumps(
        {
            "conv_id": out.conversation.conv_id,
            "harness": out.conversation.harness,
            "role": out.conversation.role,
            "clean_context": out.conversation.clean_context,
            "remote_session_id": out.conversation.remote_session_id,
            **_execution_fields(out),
            **({"pid": out.conversation.pid} if background else {}),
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
    background: bool = False,
    timeout_sec: Optional[int] = None,
) -> str:
    """Continue an existing peer session by conv_id.

    Set background=True and run the returned wait_cmd in a background shell to receive the result.
    Pass the same absolute repo_path used to start the session.
    """
    store = _get_store(repo_path)
    out = reply_peer(
        store, conv_id=conv_id, message=message, effort=effort, background=background, timeout_sec=timeout_sec
    )
    return json.dumps(
        {
            "conv_id": out.conversation.conv_id,
            "harness": out.conversation.harness,
            "turn_count": out.conversation.turn_count,
            **_execution_fields(out),
            **({"pid": out.conversation.pid, "wait_cmd": _wait_command(store, conv_id)} if background else {}),
            "diff_stat": out.diff_stat,
            "diff_excerpt": out.diff_excerpt,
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
    timeout_sec: Optional[int] = None,
    allow_unsandboxed_write: Optional[bool] = None,
    snapshot: Literal["head", "working"] = "head",
    write_set: Optional[list[str]] = None,
    write_mode: Literal["direct", "blocks"] = "direct",
    accept_cmd: Optional[str | list[str]] = None,
    extra_read_dirs: Optional[list[str]] = None,
) -> str:
    """Delegate coding and testing to a worker in an isolated Git worktree.

    Default role="coder" routes to Codex (`codex` in a `workspace-write` sandbox on branch
    `trio/<id>`). Run the returned wait_cmd in a background shell to receive the result.
    Set background=False only for short tasks that fit your host's tool timeout.
    snapshot="working" includes tracked edits and reports untracked files skipped over budget.
    write_set lists preferred repo-relative globs. write_mode="blocks" runs the harness read-only
    and applies file blocks, with warnings for scope violations. accept_cmd is an argument list
    or shell-quoted string run directly on the host in the worker's directory.
    Host acceptance failures report acceptance_failed while preserving the worker status.
    Windows permits direct writes for Claude and Antigravity with a warning by default.
    Set allow_unsandboxed_write=False to opt out.
    For direct Claude dispatch, extra_read_dirs grants scoped file-tool reads from absolute local directories.
    Pass an absolute repo_path.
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
        timeout_sec=timeout_sec,
        allow_unsandboxed_write=allow_unsandboxed_write,
        snapshot=snapshot,
        write_set=write_set,
        write_mode=write_mode,
        accept_cmd=accept_cmd,
        extra_read_dirs=extra_read_dirs,
    )
    return json.dumps(
        {
            "conv_id": out.conversation.conv_id,
            "harness": out.conversation.harness,
            "role": out.conversation.role,
            "pid": out.conversation.pid,
            "worktree_path": out.conversation.worktree_path,
            "branch_name": out.conversation.branch_name,
            "snapshot_skipped_paths": out.conversation.snapshot_skipped_paths,
            **_execution_fields(out),
            **({"wait_cmd": _wait_command(store, out.conversation.conv_id)} if background else {}),
            "diff_stat": out.diff_stat,
            "diff_excerpt": out.diff_excerpt,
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
    background: bool = False,
    timeout_sec: Optional[int] = None,
    files: Optional[list[str]] = None,
    baseline_dir: Optional[str] = None,
) -> str:
    """Get an independent zero-context code review of repository changes or a worker's worktree diff.

    Default role="reviewer" routes to Codex at `high` effort. The verdict is PASS, REVISE, or UNKNOWN. Address
    concrete findings and pass the same target_conv_id for the next round. Set background=True
    to check the verdict via trio_status. Set files to review explicit paths, including untracked
    files, and baseline_dir to compare them against copies in that directory. Pass an absolute repo_path.
    """
    store = _get_store(repo_path)
    out = review_diff(
        store,
        to=to,
        role=role,
        target_conv_id=target_conv_id,
        focus=focus,
        effort=effort,
        background=background,
        timeout_sec=timeout_sec,
        files=files,
        baseline_dir=baseline_dir,
    )
    return json.dumps(
        {
            "conv_id": out.conversation.conv_id,
            "harness": out.conversation.harness,
            **_execution_fields(out),
            **({"pid": out.conversation.pid} if background else {}),
            "verdict": out.conversation.verdict,
            "revise_count": out.conversation.revise_count,
            "escalation_advisory": out.conversation.escalation_advisory,
            "diff_stat": out.diff_stat,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
@_handle_tool_errors
def trio_retry(
    conv_id: str,
    timeout_sec: Optional[int] = None,
    background: bool = True,
    repo_path: str = ".",
) -> str:
    """Replay the original prompt of a failed, timed-out, or empty conversation in a fresh session.

    Reuses its role and harness. Clean-context agy asks get a fresh scratch directory.
    Worktree dispatch retries require a verified clean diff and a worktree that still matches
    its saved base. In-place dispatch retries require host_limit and a verified clean diff.
    Returns a new conv_id linked by retry_of.
    Pass the same absolute repo_path used to start the original conversation.
    """
    out = retry_peer(_get_store(repo_path), conv_id=conv_id, timeout_sec=timeout_sec, background=background)
    conv = out.conversation
    return json.dumps(
        {
            "conv_id": conv.conv_id, "retry_of": conv.retry_of, "harness": conv.harness, "role": conv.role,
            "mode": conv.mode, "cwd": conv.cwd, "pid": conv.pid, "verdict": conv.verdict,
            **_execution_fields(out),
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
    wait_sec: int = 0,
    tail_lines: int = 0,
    include_diff: Optional[bool] = None,
    full: Optional[bool] = None,
) -> str:
    """Check worker progress or retrieve a conversation's response and diff by conv_id.

    With conv_id, wait_sec defaults to 0 and is capped at 110 seconds per call.
    If the worker is still running, call again with the same conv_id.
    Host acceptance failures appear as acceptance_failed with an error, warning, and summary prefix.
    Use tail_lines for recent log lines or diagnostics from an empty response.
    Use full=True for the entire response and include_diff=True for stored diff details.
    response_path is the expected Markdown location. Use full=True to read the saved response from state.
    Omit conv_id to list recent summaries. Pass an absolute repo_path.
    """
    store = TrioStore(_repo_root(repo_path), read_only=True)
    if conv_id:
        if include_diff is None or full is None:
            settings = setting_section(repo_settings(store.repo_root), "status")
            if include_diff is None:
                include_diff = bool_default("include_diff", settings.get("include_diff", False))
            if full is None:
                full = bool_default("full", settings.get("full", False))
        conv = (
            wait_for_conversation(store, conv_id, min(wait_sec, MAX_STATUS_WAIT_SEC))
            if wait_sec > 0
            else refresh_worker_status(store, store.get_conversation(conv_id))
        )
        data = conv.model_dump(exclude=set() if include_diff else {"diff_stat", "diff_excerpt"})
        if not full:
            data["last_response"] = conv.last_response[:300]
        if conv.mode != "dispatch":
            data.pop("diff_status")
        data["response_path"] = str(store.response_path(conv.conv_id))
        if tail_lines > 0:
            data["log_tail"] = read_log_tail(store, conv, tail_lines)
        return json.dumps(_cap_result_lists(data, conv), ensure_ascii=False, indent=2)
    compact = {"conv_id", "harness", "role", "mode", "status", "verdict", "updated_at"}
    convs = []
    for conv in store.list_conversations(limit=limit):
        conv = refresh_worker_status(store, conv)
        row = conv.model_dump(include=compact)
        if conv.error_code:
            row["error_code"] = conv.error_code
        if conv.warnings:
            row["warnings"] = conv.warnings
        summary = conv.last_summary if conv.error_code == ACCEPTANCE_FAILED else conv.last_response or conv.last_summary
        row["last_summary"] = summary[:200]
        convs.append(_cap_result_lists(row, conv))
    return json.dumps({"conversations": convs}, ensure_ascii=False, indent=2)


@mcp.tool()
@_handle_tool_errors
def trio_apply(
    conv_id: str,
    mode: Literal["patch"] = "patch",
    repo_path: str = ".",
    allow_outside: bool = False,
    include_ignored: list[str] | None = None,
    overwrite_ignored: bool = False,
) -> str:
    """Apply a finished worker's patch to the caller's working tree after a conflict check.

    The patch includes committed, uncommitted and untracked changes since dispatch.
    Set include_ignored to repository-relative globs for ignored outputs to copy after the patch.
    Set overwrite_ignored=True to replace differing files and allow_outside=True to override write_set violations.
    Pass the original absolute repo_path.
    """
    return json.dumps(
        apply_worktree(
            _get_store(repo_path), conv_id, mode=mode, allow_outside=allow_outside,
            include_ignored=include_ignored, overwrite_ignored=overwrite_ignored,
        ),
        ensure_ascii=False, indent=2,
    )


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


@mcp.tool()
@_handle_tool_errors
def trio_gc(
    repo_path: str = ".",
    older_than_days: int = 7,
    apply: bool = False,
    include_unapplied: bool = False,
    prune_db: bool = False,
    external: bool = False,
) -> str:
    """Preview reclaimable trio state in the original repository. Pass an absolute repo_path.

    Set apply=True to delete eligible artifacts, include_unapplied=True to include old
    worktrees with unapplied changes, external=True to include external sessions recorded in
    this repository, and prune_db=True to drop expired rows with no artifacts.
    """
    result = collect_garbage(
        _repo_root(repo_path), older_than_days=older_than_days, apply=apply,
        include_unapplied=include_unapplied, prune_db=prune_db, external=external,
    )
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def run_mcp_server() -> None:
    mcp.run(transport="stdio")
