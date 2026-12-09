"""Typer CLI for trio-mcp."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from trio_mcp import __version__
from trio_mcp._subprocess import CREATE_NO_WINDOW
from trio_mcp.adapters import AgyAdapter, ClaudeAdapter, CodexAdapter
from trio_mcp.adapters.process import resolve_cli_command
from trio_mcp.config import MODES, SUPPORTED_HARNESSES, load_settings, run_defaults
from trio_mcp.housekeeping import collect_garbage, disk_usage
from trio_mcp.relay import (
    ACCEPTANCE_FAILED,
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
from trio_mcp.workspace import git_environment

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
    """Show active defaults for each mode and harness."""
    settings = load_settings(repo.resolve())
    active = {
        mode: {harness: run_defaults(settings, mode, harness) for harness in SUPPORTED_HARNESSES}
        for mode in MODES
    }
    if json_out:
        typer.echo(json.dumps({
            mode: {harness: cfg.model_dump() for harness, cfg in presets.items()}
            for mode, presets in active.items()
        }, indent=2))
        return
    table = Table(title="trio-mcp Defaults")
    table.add_column("Mode", style="bold")
    table.add_column("Harness")
    table.add_column("Effort")
    table.add_column("Timeout")
    for mode, presets in active.items():
        for harness, cfg in presets.items():
            table.add_row(mode, harness, cfg.effort or "default", f"{cfg.timeout_sec}s")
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


@app.command()
def ask(
    prompt: str = typer.Argument(..., help="Prompt to send to a peer harness."),
    to: str = typer.Option("codex", "--to", help="Harness: codex, claude, or agy."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    effort: Optional[str] = typer.Option(None, "--effort", help="Reasoning effort override."),
    model: Optional[str] = typer.Option(None, "--model", help="Optional model override."),
    timeout: Optional[int] = typer.Option(None, "--timeout", min=1, help="Worker timeout in seconds."),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Ask another harness in read-only mode and print a resumable conv_id."""
    store = TrioStore(repo)
    store.init_workspace()
    out = ask_peer(
        store,
        prompt=prompt,
        to=to,
        effort=effort,
        model=model,
        timeout_sec=timeout,
    )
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


@app.command()
def reply(
    conv_id: str = typer.Argument(..., help="Conversation or worker ID (conv_* / wrk_*)."),
    message: Optional[str] = typer.Argument(None, help="Follow-up prompt. Omit to retry."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    effort: Optional[str] = typer.Option(None, "--effort", help="Reasoning effort override."),
    model: Optional[str] = typer.Option(None, "--model", help="Optional model override."),
    timeout: Optional[int] = typer.Option(None, "--timeout", min=1, help="Worker timeout in seconds."),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Continue a conversation or retry an eligible run."""
    store = TrioStore(repo)
    if message is None:
        if effort is not None or model is not None:
            raise typer.BadParameter("A follow-up message is required to override effort or model.")
        out = retry_peer(store, conv_id=conv_id, timeout_sec=timeout, background=False)
    else:
        out = reply_peer(store, conv_id=conv_id, message=message, effort=effort, model=model, timeout_sec=timeout)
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


@app.command()
def dispatch(
    prompt: str = typer.Argument(..., help="Task prompt for isolated worker."),
    to: str = typer.Option("codex", "--to", help="Harness: codex, claude, or agy."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    worktree: bool = typer.Option(True, "--worktree/--no-worktree", help="Isolate edits in a git worktree."),
    effort: Optional[str] = typer.Option(None, "--effort", help="Reasoning effort override."),
    model: Optional[str] = typer.Option(None, "--model", help="Optional model override."),
    timeout: Optional[int] = typer.Option(None, "--timeout", min=1, help="Worker timeout in seconds."),
    bg: bool = typer.Option(False, "--bg", help="Run detached in background and return wrk_id immediately."),
    allow_unsandboxed_write: Optional[bool] = typer.Option(
        None, "--allow-unsandboxed-write/--no-allow-unsandboxed-write",
        help="Allow direct Windows writes for Claude and Antigravity (default with a warning).",
    ),
    snapshot: str = typer.Option("head", "--snapshot", help="Start from head or include working changes."),
    accept_cmd: Optional[str] = typer.Option(None, "--accept-cmd", help="Host command to run in the worker directory."),
    extra_read_dir: Optional[list[str]] = typer.Option(
        None, "--extra-read-dir", help="Absolute read-only input directory for Claude file tools. Repeat to add paths.",
    ),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Dispatch coding/testing to an isolated git worktree."""
    store = TrioStore(repo)
    store.init_workspace()
    out = dispatch_peer(
        store,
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
    c = out.conversation
    ok = c.status in IN_PROGRESS or (c.status == "done" and c.error_code != ACCEPTANCE_FAILED)
    if json_out:
        typer.echo(out.model_dump_json(indent=2))
        raise typer.Exit(0 if ok else 1)

    console.print(
        f"[bold]conv_id:[/bold] {c.conv_id}  [bold]harness:[/bold] {c.harness}  "
        f"[bold]status:[/bold] {c.status}  [bold]worktree:[/bold] {escape(c.worktree_path or '-')}"
    )
    for warning in c.warnings:
        console.print(f"[yellow]{escape(warning)}[/yellow]")
    if bg:
        if not ok:
            console.print(f"[red]Error:[/red] {escape(c.error or 'unknown error')}")
            raise typer.Exit(1)
        console.print(f"Spawned background worker (pid={c.pid}). Inspect with: trio status {c.conv_id} --repo {repo}")
        return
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


@app.command()
def review(
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    target: Optional[str] = typer.Option(None, "--target", help="Optional worker conv_id whose worktree diff to review."),
    focus: Optional[str] = typer.Option(None, "--focus", help="Optional review focus."),
    to: str = typer.Option("codex", "--to", help="Harness: codex, claude, or agy."),
    effort: Optional[str] = typer.Option(None, "--effort", help="Effort override."),
    timeout: Optional[int] = typer.Option(None, "--timeout", min=1, help="Worker timeout in seconds."),
    files: Optional[list[str]] = typer.Option(None, "--file", help="Explicit path to review. Repeat to add paths."),
    baseline_dir: Optional[Path] = typer.Option(None, "--baseline-dir", help="Directory containing earlier copies."),
    json_out: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Run zero-context independent code review on current repo or worker diff."""
    store = TrioStore(repo)
    store.init_workspace()
    out = review_diff(
        store,
        to=to,
        target_conv_id=target,
        focus=focus,
        effort=effort,
        timeout_sec=timeout,
        files=files or None,
        baseline_dir=baseline_dir,
    )
    if json_out:
        typer.echo(out.model_dump_json(indent=2))
        raise typer.Exit(0 if (out.verdict == "PASS") else 1)

    console.print(f"[bold]Verdict:[/bold] {out.verdict}  [bold]harness:[/bold] {out.conversation.harness}")
    console.print(escape(out.conversation.last_response))


@app.command()
def status(
    conv_id: Optional[str] = typer.Argument(None, help="Optional conv_id/wrk_id to inspect in full."),
    repo: Path = typer.Option(Path("."), "--repo", help="Git repository path."),
    limit: int = typer.Option(15, "--limit", help="Max rows when listing."),
) -> None:
    """Show one conversation/job in detail or list recent relay records."""
    store = TrioStore(repo, read_only=True)
    if conv_id:
        conv = refresh_worker_status(store, store.get_conversation(conv_id))
        typer.echo(conv.model_dump_json(indent=2))
        return

    rows = store.list_conversations(limit=limit)
    table = Table(title="trio-mcp Conversations")
    table.add_column("ID", style="bold")
    table.add_column("Mode")
    table.add_column("Harness")
    table.add_column("Turns")
    table.add_column("Status")
    table.add_column("Summary")
    for conv in rows:
        c = refresh_worker_status(store, conv)
        table.add_row(
            c.conv_id,
            c.mode,
            c.harness,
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
    except KeyError as exc:
        error = str(exc.args[0])
        if json_out:
            typer.echo(json.dumps({"ok": False, "error_code": "not_found", "error": error}, indent=2))
        else:
            typer.echo(error, err=True)
        raise typer.Exit(3) from exc
    except (RuntimeError, OSError) as exc:
        if json_out:
            typer.echo(json.dumps({"ok": False, "error_code": "operation_failed", "error": str(exc)}, indent=2))
        else:
            typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc

    response_path = str(store.response_path(conv.conv_id))
    if json_out:
        typer.echo(json.dumps({**conv.model_dump(), "response_path": response_path}, ensure_ascii=False, indent=2))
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
    if not isinstance(registrations, dict):
        raise ValueError(f"Expected an MCP registration table in {path}")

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
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        try:
            if backup is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(backup)
        except OSError as restore_error:
            raise RuntimeError(f"{exc}. Could not restore {path}: {restore_error}") from exc
        raise RuntimeError(f"{exc}. Previous configuration restored: {path}") from exc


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

    t_norm = target.strip().lower()
    targets = ["antigravity", "claude", "codex"] if t_norm == "all" else [t_norm]
    valid = {"antigravity", "claude", "codex"}
    for t in targets:
        if t not in valid:
            raise typer.BadParameter(f"Unknown target '{t}'. Choose from all, antigravity, claude, codex.")

    if not apply:
        console.print(f"[bold]Executable:[/bold] {exe} {' '.join(args)}")
        if "antigravity" in targets:
            ag_path = Path.home() / ".gemini" / "config" / "mcp_config.json"
            snippet = {"mcpServers": {name: {"command": exe, "args": args}}}
            console.print(f"\n[bold]Antigravity ({ag_path}):[/bold]\n{json.dumps(snippet, indent=2)}")
        if "claude" in targets:
            console.print(f"\n[bold]Claude Code:[/bold]\nclaude mcp add -s user {name} -- {exe} {' '.join(args)}")
        if "codex" in targets:
            console.print(f"\n[bold]Codex:[/bold]\ncodex mcp add {name} -- {exe} {' '.join(args)}")
        console.print("\nRun again with [bold]--apply[/bold] to register automatically.")
        return

    failed = False
    succeeded = 0
    for target_name in targets:
        if t_norm == "all" and target_name in {"claude", "codex"} and not resolve_cli_command(target_name, [])[1]:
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
                existing.setdefault("mcpServers", {})[name] = {"command": exe, "args": args}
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
