"""Typer CLI for trio-mcp."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tomllib
from functools import wraps
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Column, Table

from trio_mcp import __version__
from trio_mcp._subprocess import CREATE_NO_WINDOW
from trio_mcp.adapters import AgyAdapter, ClaudeAdapter, CodexAdapter
from trio_mcp.adapters.process import resolve_cli_command
from trio_mcp.config import PEERS, load_settings, preference_text, role_profiles
from trio_mcp.formatting import (
    TOOL_ERRORS, conversation_result, error_result, exception_result, read_results, status_record,
)
from trio_mcp.housekeeping import collect_garbage, disk_usage
from trio_mcp.relay import (
    ACCEPTANCE_FAILED,
    RelayOutcome,
    apply_worktree,
    ask_peer,
    cleanup_worktree,
    dispatch_peer,
    reply_peer,
    retry_peer,
    review_diff,
)
from trio_mcp.runner import cancel_conversation, refresh_worker_status, wait_for_conversation
from trio_mcp.delivery import get_worktree_diff
from trio_mcp.store import IN_PROGRESS, TrioStore
from trio_mcp.workspace import git_environment, is_link

app = typer.Typer(
    help="trio-mcp: Lightweight three-harness MCP bridge (Claude Code, Codex, Antigravity).",
    no_args_is_help=True,
)
console = Console()


def _resolve_trio_executable() -> str:
    found = shutil.which("trio")
    if found:
        return str(Path(found).resolve())
    candidate = Path(sys.executable).parent / ("trio.exe" if os.name == "nt" else "trio")
    if candidate.exists():
        return str(candidate.resolve())
    return str(Path(sys.executable).resolve())


@app.command()
def version() -> None:
    """Show trio-mcp version."""
    console.print(f"trio-mcp {__version__}")


@app.command()
def roles(
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Show the configured route for each task."""
    active = role_profiles(load_settings(TrioStore(repo, read_only=True).repo_root))
    if json_out:
        typer.echo(json.dumps(active, indent=2))
        return
    table = Table(
        "Role", "Backend", Column("Model", overflow="fold"), "Effort", "Timeout", "Enabled",
        title="trio-mcp Roles", box=None, pad_edge=False, collapse_padding=True,
    )
    for role, cfg in active.items():
        table.add_row(
            role, cfg["backend"], escape(cfg["model"] or "default"), escape(cfg["effort"] or "default"),
            f"{cfg['timeout_sec']}s", "yes" if cfg["enabled"] else "no",
        )
    console.print(table)


@app.command()
def doctor(
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Check Git, the three official AI CLIs, and repository-local disk usage."""
    git_path = shutil.which("git")
    git_ver = ""
    if git_path:
        p = subprocess.run(
            [git_path, "--version"], env=git_environment(), capture_output=True, text=True, check=False,
            creationflags=CREATE_NO_WINDOW,
        )
        git_ver = p.stdout.strip()

    tools = {"git": {"status": "OK" if git_path else "MISSING", "version": git_ver, "detail": git_path or ""}}
    healthy_harnesses = 0
    for adapter in (ClaudeAdapter(), CodexAdapter(), AgyAdapter()):
        h = adapter.health_check()
        tool_status = "OK" if (h.installed and h.authenticated) else ("NO_AUTH" if h.installed else "MISSING")
        healthy_harnesses += tool_status == "OK"
        tools[h.name] = {"status": tool_status, "version": h.version, "detail": h.auth_detail}

    ok = bool(git_path) and healthy_harnesses >= 2
    usage = disk_usage(TrioStore(repo, read_only=True))
    if json_out:
        typer.echo(json.dumps({"ok": ok, "tools": tools, "disk_usage": usage}, indent=2))
    else:
        table = Table(title="trio-mcp Environment Doctor")
        table.add_column("Tool", style="bold")
        table.add_column("Status")
        table.add_column("Version")
        table.add_column("Auth / Detail")
        for name, tool in tools.items():
            table.add_row(name, tool["status"], escape(tool["version"] or "-"), escape(tool["detail"]))
        console.print(table)
        sizes = Table(title=escape(usage["path"]))
        sizes.add_column("Subdirectory")
        sizes.add_column("Bytes", justify="right")
        for name, size in usage["subdirectories"].items():
            sizes.add_row(escape(name), f"{size:,}")
        sizes.add_row("Total (including root files)", f"{usage['total_bytes']:,}")
        console.print(sizes)
    if not ok:
        raise typer.Exit(1)


def _emit(data: dict) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def _task_command(fn):
    """Use the same errors for agent-facing CLI commands and MCP."""
    @wraps(fn)
    def command(**kwargs):
        try:
            return fn(**kwargs)
        except typer.Exit:
            raise
        except TOOL_ERRORS as exc:
            data = exception_result(exc, kwargs.get("conv_id"))
            if kwargs.get("sync") is False or kwargs.get("json_out") or fn.__name__ == "result":
                _emit(data)
            else:
                typer.echo(data["error"], err=True)
            raise typer.Exit(3 if data["error_code"] == "not_found" else 1) from exc

    return app.command()(command)


def _background_output(store: TrioStore, out: RelayOutcome, json_out: bool) -> None:
    conv = out.conversation
    if json_out:
        typer.echo(out.model_dump_json(indent=2))
    else:
        _emit(conversation_result(store, conv))
    ok = conv.status in IN_PROGRESS or (conv.status == "done" and not conv.error_code)
    raise typer.Exit(0 if ok else 1)


@_task_command
def preferences() -> None:
    """Show your delegation preferences, or Trio's built-in guidance if none are set."""
    if text := preference_text():
        # A Windows pipe may otherwise transcode the host's instructions to its local code page.
        typer.echo(text.encode("utf-8"), nl=not text.endswith("\n"))


_BG = typer.Option(False, "--bg", hidden=True)
_SYNC = typer.Option(False, "--sync", help="Wait for completion. By default, return the job ID immediately.")
_PEER_HELP = f"Optional peer ({', '.join(PEERS)})."
_PROMPT = typer.Argument(..., metavar="[PEER] PROMPT", help=_PEER_HELP + " Quote the prompt as one argument.")


def _background(bg: bool, sync: bool) -> bool:
    if bg and sync:
        raise ValueError("Choose either --sync or --bg.")
    return not sync


def _peer(name: str | None, to: str | None, role: str | None = None) -> str | None:
    if role is not None and (name is not None or to is not None):
        raise ValueError("--role cannot be combined with PEER or --to.")
    if name is not None and to is not None:
        raise ValueError("Choose either PEER or --to.")
    if name is None:
        return None
    name = name.strip().lower()
    if name not in PEERS:
        raise ValueError(f"Unknown peer '{name}'. Choose from {', '.join(PEERS)}.")
    return name


def _peer_prompt(args: list[str], to: str | None, role: str | None = None) -> tuple[str | None, str]:
    if len(args) not in (1, 2):
        raise ValueError("Expected [PEER] PROMPT. Quote the prompt as one argument.")
    return _peer(args[0] if len(args) == 2 else None, to, role), args[-1]


@_task_command
def ask(
    args: list[str] = _PROMPT,
    role: Optional[str] = typer.Option(None, "--role", help="Legacy role (technical, design or second_opinion)."),
    files: Optional[list[str]] = typer.Option(None, "--file", help="Repository file for context. Repeatable."),
    to: Optional[str] = typer.Option(None, "--to", help="Select a CLI directly (codex, claude or agy)."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    effort: Optional[str] = typer.Option(None, "--effort", help="Reasoning effort override."),
    model: Optional[str] = typer.Option(None, "--model", help="Optional model override."),
    timeout: Optional[int] = typer.Option(None, "--timeout", min=1, help="Worker timeout in seconds."),
    bg: bool = _BG,
    sync: bool = _SYNC,
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Ask a read-only question."""
    bg = _background(bg, sync)
    peer, prompt = _peer_prompt(args, to, role)
    store = TrioStore(repo)
    out = ask_peer(
        store,
        peer=peer,
        role=role,
        targets=files,
        background=bg,
        prompt=prompt,
        to=to,
        effort=effort,
        model=model,
        timeout_sec=timeout,
    )
    if bg:
        _background_output(store, out, json_out)
    if json_out:
        typer.echo(out.model_dump_json(indent=2))
        raise typer.Exit(0 if (out.turn and out.turn.ok) else 1)

    c = out.conversation
    t = out.turn
    console.print(
        f"[bold]conv_id:[/bold] {c.conv_id}  [bold]harness:[/bold] {c.harness}  "
        f"[bold]session:[/bold] {c.remote_session_id or '-'}"
    )
    if t and t.ok:
        console.print(escape(t.response_text))
    else:
        console.print(f"[red]Error:[/red] {escape((t.raw_error if t else c.error) or 'unknown error')}")
        raise typer.Exit(1)


@_task_command
def reply(
    conv_id: str = typer.Argument(..., help="Conversation or worker ID (conv_* / wrk_*)."),
    message: Optional[str] = typer.Argument(None, help="Follow-up prompt. Omit to retry."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    effort: Optional[str] = typer.Option(None, "--effort", help="Reasoning effort override."),
    model: Optional[str] = typer.Option(None, "--model", help="Optional model override."),
    timeout: Optional[int] = typer.Option(None, "--timeout", min=1, help="Worker timeout in seconds."),
    bg: bool = _BG,
    sync: bool = _SYNC,
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Continue a conversation or retry an eligible run."""
    bg = _background(bg, sync)
    store = TrioStore(repo)
    if message is None:
        if effort is not None or model is not None:
            raise ValueError("A follow-up message is required to override effort or model.")
        out = retry_peer(store, conv_id=conv_id, timeout_sec=timeout, background=bg)
    else:
        out = reply_peer(
            store, conv_id=conv_id, message=message, effort=effort, model=model, timeout_sec=timeout, background=bg,
        )
    if bg:
        _background_output(store, out, json_out)
    c = out.conversation
    t = out.turn
    acceptance_failed = c.error_code == ACCEPTANCE_FAILED
    if json_out:
        typer.echo(out.model_dump_json(indent=2))
        raise typer.Exit(0 if t and t.ok and not acceptance_failed else 1)

    console.print(f"[bold]conv_id:[/bold] {c.conv_id} (turn {c.turn_count}, harness={c.harness})")
    if acceptance_failed and c.error:
        console.print(f"[yellow]{escape(c.error)}[/yellow]")
    if t and t.ok:
        console.print(escape(t.response_text))
        if out.diff_stat:
            console.print(f"\n[bold]Worktree diff stat:[/bold]\n{escape(out.diff_stat)}")
    else:
        console.print(f"[red]Error:[/red] {escape((t.raw_error if t else c.error) or 'unknown error')}")
        raise typer.Exit(1)
    if acceptance_failed:
        raise typer.Exit(1)


@_task_command
def dispatch(
    args: list[str] = _PROMPT,
    to: Optional[str] = typer.Option(None, "--to", help="Select a CLI directly (codex, claude or agy)."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    worktree: bool = typer.Option(True, "--worktree/--no-worktree", help="Isolate edits in a git worktree."),
    effort: Optional[str] = typer.Option(None, "--effort", help="Reasoning effort override."),
    model: Optional[str] = typer.Option(None, "--model", help="Optional model override."),
    timeout: Optional[int] = typer.Option(None, "--timeout", min=1, help="Worker timeout in seconds."),
    allow_unsandboxed_write: Optional[bool] = typer.Option(
        None, "--allow-unsandboxed-write/--no-allow-unsandboxed-write",
        help="Allow direct Windows writes for Claude and Antigravity (default with a warning).",
    ),
    snapshot: str = typer.Option("head", "--snapshot", help="Start from head or include working changes."),
    accept_cmd: Optional[str] = typer.Option(None, "--accept-cmd", help="Host command to run in the worker directory."),
    extra_read_dir: Optional[list[str]] = typer.Option(
        None, "--extra-read-dir", help="Absolute read-only input directory for Claude file tools. Repeat to add paths.",
    ),
    bg: bool = _BG,
    sync: bool = _SYNC,
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Dispatch coding/testing to an isolated git worktree."""
    bg = _background(bg, sync)
    peer, prompt = _peer_prompt(args, to)
    store = TrioStore(repo)
    out = dispatch_peer(
        store,
        peer=peer,
        prompt=prompt,
        to=to,
        use_worktree=worktree,
        effort=effort,
        model=model,
        timeout_sec=timeout,
        background=bg,
        allow_unsandboxed_write=allow_unsandboxed_write,
        snapshot=snapshot,
        accept_cmd=accept_cmd,
        extra_read_dirs=extra_read_dir or None,
    )
    if bg:
        _background_output(store, out, json_out)
    c = out.conversation
    ok = c.status == "done" and c.error_code != ACCEPTANCE_FAILED
    if json_out:
        typer.echo(out.model_dump_json(indent=2))
        raise typer.Exit(0 if ok else 1)

    console.print(
        f"[bold]conv_id:[/bold] {c.conv_id}  [bold]harness:[/bold] {c.harness}  "
        f"[bold]status:[/bold] {c.status}  [bold]worktree:[/bold] {escape(c.worktree_path or '-')}"
    )
    for warning in c.warnings:
        console.print(f"[yellow]{escape(warning)}[/yellow]")
    t = out.turn
    if t and t.ok:
        console.print(escape(t.response_text))
        if out.diff_stat:
            console.print(f"\n[bold]Worktree diff stat:[/bold]\n{escape(out.diff_stat)}")
    else:
        console.print(f"[red]Error:[/red] {escape((t.raw_error if t else c.error) or 'unknown error')}")
        raise typer.Exit(1)
    if not ok:
        raise typer.Exit(1)


@_task_command
def review(
    peer: Optional[str] = typer.Argument(None, metavar="PEER", help=_PEER_HELP),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    target: Optional[str] = typer.Option(None, "--target", help="Optional worker conv_id whose worktree diff to review."),
    focus: Optional[str] = typer.Option(None, "--focus", help="Optional review focus."),
    to: Optional[str] = typer.Option(None, "--to", help="Select a CLI directly (codex, claude or agy)."),
    effort: Optional[str] = typer.Option(None, "--effort", help="Effort override."),
    timeout: Optional[int] = typer.Option(None, "--timeout", min=1, help="Worker timeout in seconds."),
    files: Optional[list[str]] = typer.Option(None, "--file", help="Explicit path to review. Repeat to add paths."),
    baseline_dir: Optional[Path] = typer.Option(None, "--baseline-dir", help="Directory containing earlier copies."),
    bg: bool = _BG,
    sync: bool = _SYNC,
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Run zero-context independent code review on current repo or worker diff."""
    bg = _background(bg, sync)
    peer = _peer(peer, to)
    store = TrioStore(repo)
    out = review_diff(
        store,
        peer=peer,
        to=to,
        target_conv_id=target,
        focus=focus,
        effort=effort,
        timeout_sec=timeout,
        files=files or None,
        baseline_dir=baseline_dir,
        background=bg,
    )
    if bg:
        _background_output(store, out, json_out)
    if json_out:
        typer.echo(out.model_dump_json(indent=2))
        raise typer.Exit(0 if (out.verdict == "PASS") else 1)

    console.print(f"[bold]Verdict:[/bold] {out.verdict}  [bold]harness:[/bold] {out.conversation.harness}")
    console.print(escape(out.conversation.last_response))


@_task_command
def result(
    ids: list[str] = typer.Argument(..., help="One or more conversation IDs, in output order."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    response_only: bool = typer.Option(False, "--response-only", help="Return unabridged answers without diagnostics."),
) -> None:
    """Read compact JSON now. Running jobs are reported without waiting."""
    rows = read_results(TrioStore(repo, read_only=True), ids, response_only=response_only)
    _emit(rows[0] if len(rows) == 1 else {"results": rows})
    if any(row.get("error_code") == "not_found" for row in rows):
        raise typer.Exit(3)
    if any(row.get("error_code") or row["status"] in {"failed", "timeout"} for row in rows):
        raise typer.Exit(1)


@_task_command
def status(
    conv_id: Optional[str] = typer.Argument(None, help="Optional conv_id/wrk_id to inspect in full."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    json_out: bool = typer.Option(False, "--json", help="List recent jobs as compact JSON."),
    limit: int = typer.Option(15, "--limit", help="Max rows when listing."),
) -> None:
    """Show one conversation/job in detail or list recent relay records."""
    store = TrioStore(repo, read_only=True)
    if conv_id:
        conv = refresh_worker_status(store, store.get_conversation(conv_id))
        typer.echo(json.dumps(status_record(store, conv), ensure_ascii=False, indent=2))
        return

    rows = store.list_conversations(limit=limit)
    if json_out:
        _emit({"conversations": [conversation_result(store, refresh_worker_status(store, c), row=True) for c in rows]})
        return
    table = Table(title="trio-mcp Conversations")
    table.add_column("ID", style="bold")
    table.add_column("Mode")
    table.add_column("Peer")
    table.add_column("Turns")
    table.add_column("Status")
    table.add_column("Summary")
    for conv in rows:
        c = refresh_worker_status(store, conv)
        table.add_row(
            c.conv_id,
            c.mode,
            c.peer or c.harness,
            str(c.turn_count),
            c.status,
            escape(c.last_summary[:80]),
        )
    console.print(table)


@app.command()
def wait(
    conv_id: str = typer.Argument(..., help="Conversation or worker ID to wait for."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    timeout: float = typer.Option(3600, "--timeout", min=0, help="Maximum seconds to wait."),
    interval: float = typer.Option(3, "--interval", help="Seconds between status checks."),
    json_out: bool = typer.Option(False, "--json", help="Print the full status as JSON."),
    compact: bool = typer.Option(False, "--compact", help="Print the compact MCP result as JSON."),
) -> None:
    """Wait for a conversation to finish and exit with its outcome."""
    if not math.isfinite(timeout):
        raise typer.BadParameter("Must be finite.", param_hint="--timeout")
    if not math.isfinite(interval) or interval <= 0:
        raise typer.BadParameter("Must be finite and greater than zero.", param_hint="--interval")
    try:
        store = TrioStore(repo, read_only=True)
        if not store.repo_root.is_dir():
            raise KeyError(f"Unknown repository: {store.repo_root}")
        conv = wait_for_conversation(store, conv_id, timeout, interval=interval)
    except (KeyError, RuntimeError, OSError) as exc:
        missing = isinstance(exc, KeyError)
        code = "not_found" if missing else "operation_failed"
        error = str(exc.args[0]) if missing and exc.args else str(exc)
        if json_out:
            typer.echo(json.dumps({"ok": False, "error_code": code, "error": error}, indent=2))
        elif compact:
            typer.echo(json.dumps(error_result(code, error, conv_id), ensure_ascii=False, separators=(",", ":")))
        else:
            typer.echo(error, err=True)
        raise typer.Exit(3 if missing else 1) from exc

    response_path = str(store.response_path(conv.conv_id))
    if json_out:
        typer.echo(json.dumps({**status_record(store, conv), "response_path": response_path}, ensure_ascii=False, indent=2))
    elif compact:
        typer.echo(json.dumps(conversation_result(store, conv), ensure_ascii=False, separators=(",", ":")))
    else:
        acceptance_exit = conv.acceptance.exit_code if conv.acceptance else "-"
        summary = "\n".join(conv.last_summary.splitlines()[:15])
        typer.echo(
            f"conv_id: {conv.conv_id}  harness: {conv.harness}  status: {conv.status}\n"
            f"error_code: {conv.error_code or '-'}\nerror: {conv.error or '-'}\n"
            f"acceptance exit code: {acceptance_exit}\n"
            f"diff_stat:\n{conv.diff_stat or '-'}\nlast_summary:\n{summary or '-'}\n"
            f"response_path: {response_path}"
        )
    if conv.status in IN_PROGRESS:
        typer.echo(f"Wait timed out after {timeout:g} seconds.", err=True)
        raise typer.Exit(2)
    if conv.status != "done" or conv.error_code == ACCEPTANCE_FAILED:
        raise typer.Exit(1)


@app.command()
def cancel(
    conv_id: str = typer.Argument(..., help="Conversation or worker ID to cancel."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    json_out: bool = typer.Option(False, "--json", help="Print the full status as JSON."),
) -> None:
    """Stop a running worker and mark its conversation as cancelled."""
    try:
        conv = cancel_conversation(TrioStore(repo), conv_id)
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        error = str(exc.args[0]) if isinstance(exc, KeyError) else str(exc)
        if json_out:
            typer.echo(json.dumps({"ok": False, "error": error}, ensure_ascii=False))
        else:
            typer.echo(error, err=True)
        raise typer.Exit(1) from exc
    if json_out:
        typer.echo(conv.model_dump_json(indent=2))
    else:
        typer.echo(f"{conv.conv_id}: {conv.error}")


@app.command()
def diff(
    conv_id: str = typer.Argument(..., help="Worker conv_id (wrk_*)."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
) -> None:
    """Show current git diff inside a worker's isolated worktree."""
    store = TrioStore(repo)
    conv, stat, excerpt = get_worktree_diff(store, conv_id)
    console.print(f"[bold]conv_id:[/bold] {conv.conv_id}  [bold]branch:[/bold] {conv.branch_name or '-'}")
    console.print(escape(stat or "(clean)"))
    if excerpt:
        console.print(escape(excerpt))


@app.command()
def apply(
    conv_id: str = typer.Argument(..., help="Worker conv_id (wrk_*)."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    include_ignored: Optional[list[str]] = typer.Option(None, "--include-ignored", help="Copy ignored files matching this repo-relative glob. Repeatable."),
    overwrite_ignored: bool = typer.Option(False, "--overwrite-ignored", help="Replace differing ignored outputs at the destination."),
) -> None:
    """Apply a finished worker's patch to the caller's working tree."""
    try:
        result = apply_worktree(
            TrioStore(repo), conv_id, include_ignored=include_ignored or None, overwrite_ignored=overwrite_ignored,
        )
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise typer.Exit(1) from exc
    console.print_json(data=result)
    if not result["ok"]:
        raise typer.Exit(1)


@app.command()
def cleanup(
    conv_id: str = typer.Argument(..., help="Worker conv_id (wrk_*) to clean up."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    keep_branch: bool = typer.Option(False, "--keep-branch", help="Keep the trio/<conv_id> git branch."),
    force: bool = typer.Option(False, "--force", help="Remove the worktree even if it has local changes or commits."),
) -> None:
    """Remove a temporary worker git worktree and branch."""
    store = TrioStore(repo)
    res = cleanup_worktree(store, conv_id, delete_branch=not keep_branch, force=force)
    console.print_json(data=res)
    if not res["cleaned"]:
        raise typer.Exit(1)


@app.command()
def gc(
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    older_than_days: int = typer.Option(7, "--older-than-days", min=0, help="Age threshold for terminal conversations."),
    apply_changes: bool = typer.Option(False, "--apply", help="Delete eligible items."),
    include_unapplied: bool = typer.Option(False, "--include-unapplied", help="Include old worktrees with unapplied changes."),
    prune_db: bool = typer.Option(False, "--prune-db", help="Drop expired conversation rows with no remaining artifacts."),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Preview or reclaim expired worktrees and other trio state."""
    try:
        result = collect_garbage(
            repo, older_than_days=older_than_days, apply=apply_changes,
            include_unapplied=include_unapplied, prune_db=prune_db,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        result = {"ok": False, "errors": [str(exc)]}
    if json_out:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if "categories" in result:
            table = Table(title="Trio GC (applied)" if apply_changes else "Trio GC (dry run)")
            table.add_column("Category")
            table.add_column("Items", justify="right")
            table.add_column("Bytes", justify="right")
            for category, stats in result["categories"].items():
                label = category.replace("_", " ")
                if category == "unapplied_changes" and not include_unapplied:
                    label += " (retained)"
                items = [escape(item) for item in stats.get("items", [])]
                if stats.get("omitted"):
                    items.append(f"and {stats['omitted']} more")
                table.add_row("\n".join([label, *items]), str(stats["count"]), f"{stats['bytes']:,}")
            table.add_row("Total", str(result["total"]["count"]), f"{result['total']['bytes']:,}")
            console.print(table)
        for error in result.get("errors", []):
            console.print(f"[red]{escape(error)}[/red]")
    if not result["ok"]:
        raise typer.Exit(1)


@app.command()
def mcp() -> None:
    """Start the trio-mcp stdio MCP server."""
    from trio_mcp.mcp_server import run_mcp_server

    run_mcp_server()


def _codex_registration(text: str, name: str, exe: str, args: list[str]) -> str:
    """Patch single-line stdio settings and verify the entire document before writing."""
    expected = tomllib.loads(text)
    servers = expected.get("mcp_servers")
    entry = servers.get(name) if isinstance(servers, dict) else None
    unsupported = f"Unsupported Codex layout for [mcp_servers.{name}]. Use a table with single-line command and args."
    if not isinstance(entry, dict) or not isinstance(entry.get("command"), str) or "url" in entry:
        raise ValueError(unsupported)
    if "args" in entry and (not isinstance(entry["args"], list) or not all(isinstance(s, str) for s in entry["args"])):
        raise ValueError(unsupported)

    lines = text.splitlines(keepends=True)
    headers = []
    for index, line in enumerate(lines):
        if not line.lstrip().startswith("["):
            continue
        try:
            header = tomllib.loads(line)
        except tomllib.TOMLDecodeError:
            continue  # A line in a multiline value.
        if header == {"mcp_servers": {name: {}}}:
            headers.append(index)
    if len(headers) != 1:
        raise ValueError(unsupported)

    start = headers[0] + 1
    replacements = {"command": exe, "args": args}
    if "tool_timeout_sec" not in entry:
        replacements["tool_timeout_sec"] = 360
    pending = replacements.copy()
    for index in range(start, len(lines)):
        line = lines[index]
        if line.lstrip().startswith("["):
            break
        match = re.match(r"[ \t]*(command|args)[ \t]*=[ \t]*", line)
        if not match:
            continue
        key = match[1]
        if key not in pending or key not in entry:
            raise ValueError(unsupported)
        # A '#' inside a quoted path does not terminate the assignment.
        for end in re.finditer(r"#|$", line):
            assignment = line[:end.start()].rstrip()
            try:
                parsed = tomllib.loads(assignment)
            except tomllib.TOMLDecodeError:
                continue
            if parsed == {key: entry[key]}:
                value = json.dumps(pending.pop(key), ensure_ascii=False)
                lines[index] = line[:match.end()] + value + line[len(assignment):]
                break
        else:
            raise ValueError(unsupported)

    if pending.keys() & entry.keys():
        raise ValueError(unsupported)
    newline = "\r\n" if lines[start - 1].endswith("\r\n") else "\n"
    lines[start:start] = [f"{key} = {json.dumps(value, ensure_ascii=False)}{newline}" for key, value in pending.items()]
    result = "".join(lines)
    entry.update(replacements)
    if tomllib.loads(result) != expected:
        raise ValueError(unsupported)
    return result


def _register_mcp_cli(target: str, name: str, exe: str, args: list[str]) -> None:
    """Replace a user registration, restoring the exact config if either CLI step fails."""
    if target == "claude":
        path = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home())) / ".claude.json"
        scope = ["-s", "user"]
    else:
        path = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
        scope = []
    backup = path.read_bytes() if path.exists() else None
    config = (json.loads(backup) if target == "claude" else tomllib.loads(backup.decode("utf-8"))) if backup else {}
    if not isinstance(config, dict):
        raise ValueError(f"Expected a configuration object in {path}")
    registrations = config.get("mcpServers" if target == "claude" else "mcp_servers", {})
    if not isinstance(registrations, dict) or not isinstance(registrations.get(name, {}), dict):
        raise ValueError(f"Expected an MCP registration table in {path}")

    # Reject unsupported user layouts before either CLI command can change the file.
    codex_text = None
    if target == "codex" and name in registrations:
        codex_text = _codex_registration(backup.decode("utf-8"), name, exe, args)

    def run(arguments: list[str]) -> None:
        argv, _ = resolve_cli_command(target, ["mcp", *arguments])
        if not argv:
            raise RuntimeError(f"{target} binary not found in PATH")
        result = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            creationflags=CREATE_NO_WINDOW, timeout=30,
        )
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout).strip() or f"{target} exited {result.returncode}")

    try:
        if name in registrations:
            run(["remove", *scope, name])
        run(["add", *scope, name, "--", exe, *args])
        if target == "codex":
            if codex_text is None:
                codex_text = _codex_registration(path.read_bytes().decode("utf-8"), name, exe, args)
            path.write_bytes(codex_text.encode("utf-8"))
        elif name in registrations:
            current = json.loads(path.read_bytes())
            servers = current.setdefault("mcpServers", {})
            servers[name] = {
                **servers.get(name, {}), **registrations[name], "type": "stdio", "command": exe, "args": args,
            }
            text = json.dumps(current, indent=2, ensure_ascii=False) + "\n"
            path.write_bytes(text.encode("utf-8"))
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        try:
            if backup is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(backup)
        except OSError as restore_error:
            raise RuntimeError(f"{exc}. Could not restore {path}: {restore_error}") from exc
        raise RuntimeError(f"{exc}. Previous configuration restored: {path}") from exc


def _targets(target: str) -> list[str]:
    hosts = ["antigravity", "claude", "codex"]
    target = target.strip().lower()
    if target == "all":
        return hosts
    if target not in hosts:
        raise typer.BadParameter(f"Unknown target '{target}'. Choose from all, antigravity, claude, codex.")
    return [target]


@app.command("setup-skill")
def setup_skill(
    target: str = typer.Option("all", "--target", help="all|antigravity|claude|codex"),
    apply: bool = typer.Option(False, "--apply", help="Install the bundled Trio skill."),
    force: bool = typer.Option(False, "--force", help="Replace a different copy of the same skill."),
) -> None:
    """Preview or install the skill independently of MCP registration."""
    home = Path.home()
    roots = {
        "antigravity": home / ".gemini" / "config",
        "claude": Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude"),
        "codex": Path(os.environ.get("CODEX_HOME") or home / ".codex"),
    }
    source = Path(__file__).parent / "skills" / "trio"
    changes = []
    for host in _targets(target):
        dest = roots[host] / "skills" / "trio"
        for name in (["SKILL.md", "agents/openai.yaml"] if host == "codex" else ["SKILL.md"]):
            path = dest / name
            if any(is_link(p) for p in (dest, path.parent, path)):
                raise typer.BadParameter(f"Refusing to replace a linked skill at {path}")
            content = (source / name).read_bytes()
            if path.exists():
                if path.read_bytes() == content:
                    typer.echo(f"Current  {path}")
                    continue
                if apply and not force:
                    raise typer.BadParameter(f"Different skill at {path}. Use --force to replace it.")
            typer.echo(f"{'Update' if path.exists() else 'Install'}  {path}")
            changes.append((path, content))
    if not apply:
        if changes:
            typer.echo("Run again with --apply to install.")
        return
    for path, content in changes:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


@app.command("setup-mcp")
def setup_mcp(
    target: str = typer.Option("all", "--target", help="Target harness: all|antigravity|claude|codex"),
    apply: bool = typer.Option(False, "--apply", help="Apply configuration instead of dry-run print."),
    name: str = typer.Option("trio", "--name", help="MCP server key name."),
) -> None:
    """Print or apply stdio MCP registration for Antigravity, Claude Code, and Codex."""
    exe = _resolve_trio_executable()
    args = ["mcp"]
    if exe.lower().endswith("python.exe") or Path(exe).name.startswith("python"):
        args = ["-m", "trio_mcp.cli", "mcp"]

    targets = _targets(target)

    if not apply:
        console.print(f"[bold]Executable:[/bold] {exe} {' '.join(args)}")
        if "antigravity" in targets:
            ag_path = Path.home() / ".gemini" / "config" / "mcp_config.json"
            snippet = {"mcpServers": {name: {"command": exe, "args": args, "timeoutSeconds": 360}}}
            console.print(f"\n[bold]Antigravity ({ag_path}):[/bold]\n{json.dumps(snippet, indent=2)}")
        if "claude" in targets:
            console.print(f"\n[bold]Claude Code:[/bold]\nclaude mcp add -s user {name} -- {exe} {' '.join(args)}")
        if "codex" in targets:
            console.print(f"\n[bold]Codex:[/bold]\ncodex mcp add {name} -- {exe} {' '.join(args)}")
            console.print("Set tool_timeout_sec = 360 if absent.")
        console.print("\nRun again with [bold]--apply[/bold] to register automatically.")
        return

    failed = False
    succeeded = 0
    for target_name in targets:
        if len(targets) > 1 and target_name in {"claude", "codex"} and not resolve_cli_command(target_name, [])[1]:
            console.print(f"[yellow]SKIPPED[/yellow] {target_name}: binary not found in PATH")
            continue
        try:
            if target_name == "antigravity":
                ag_path = Path.home() / ".gemini" / "config" / "mcp_config.json"
                ag_path.parent.mkdir(parents=True, exist_ok=True)
                text = ag_path.read_text(encoding="utf-8") if ag_path.exists() else ""
                existing = json.loads(text) if text.strip() else {}
                if not isinstance(existing, dict) or not isinstance(existing.get("mcpServers", {}), dict):
                    raise ValueError(f"Expected an MCP configuration object in {ag_path}")
                registration = existing.setdefault("mcpServers", {}).setdefault(name, {})
                if not isinstance(registration, dict):
                    raise ValueError(f"Expected a server configuration object for {name} in {ag_path}")
                registration.update(command=exe, args=args, timeoutSeconds=360)
                ag_path.write_text(json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            else:
                _register_mcp_cli(target_name, name, exe, args)
            console.print(f"[green]OK[/green] {target_name} registered '{name}'")
            succeeded += 1
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            failed = True
            console.print(f"[red]FAILED[/red] {target_name}: {escape(str(exc))}")
    if failed or not succeeded:
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
