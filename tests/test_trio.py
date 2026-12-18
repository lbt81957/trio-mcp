import asyncio
import json
import os
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
import tomllib
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path
from threading import Barrier, Event, Thread
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mcp.client.session import ClientSession
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import METHOD_NOT_FOUND, ErrorData, ListRootsResult, Root
from typer.testing import CliRunner

from trio_mcp import acceptance, cli, config, formatting, housekeeping, mcp_server, delivery, relay, review, runner, store as store_module, worker, workspace
from trio_mcp._subprocess import CREATE_NO_WINDOW
from trio_mcp.adapters import agy, claude, codex
from trio_mcp.adapters.base import AdapterHealth, TurnResult
from trio_mcp.adapters.process import ProcessResult, build_clean_env, resolve_cli_command, run_cli_subprocess
from trio_mcp.config import auto_gc_enabled, load_settings, run_defaults, sync_wait_seconds
from trio_mcp.mcp_server import mcp
from trio_mcp.store import AcceptanceResult, ConversationRecord, TrioStore, utc_now_iso


class FakeAdapter:
    def __init__(self, name="codex", response="Peer response", edit=None):
        self.name = name
        self.response = response
        self.edit = edit
        self.calls = []

    def run_turn(self, **kwargs):
        self.calls.append(kwargs)
        if self.edit:
            self.edit(kwargs["cwd"])
        return TurnResult(
            adapter_name=self.name,
            ok=True,
            model=kwargs["model"],
            session_id=kwargs["session_id"] or f"{self.name}-session",
            response_text=self.response,
        )


def git(repo, *args, check=True):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=check, capture_output=True, text=True, encoding="utf-8",
        creationflags=CREATE_NO_WINDOW,
    )


def stage_index_only_edit(repo):
    blob = workspace.git_run(repo, "hash-object", "-w", "--stdin", data=b"staged edit only\n").stdout.strip()
    git(repo, "update-index", "--cacheinfo", f"100644,{blob},tracked.txt")
    assert not git(repo, "diff", "HEAD", "--", "tracked.txt").stdout
    assert git(repo, "diff", "--cached", "--name-only").stdout.strip() == "tracked.txt"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    user_home = tmp_path / "user"
    user_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: user_home))
    monkeypatch.delenv("TRIO_DEFAULT_REPO", raising=False)
    return user_home


@pytest.fixture
def store(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.name", "Trio Tests")
    git(repo, "config", "user.email", "trio@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    git(repo, "commit", "-m", "Base commit")
    return TrioStore(repo)


def commit_edit(cwd):
    (cwd / "tracked.txt").write_text("committed worker edit\n", encoding="utf-8")
    git(cwd, "add", "tracked.txt")
    git(cwd, "commit", "-m", "Worker edit")


def save_running(store, conv_id, pid=None):
    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=conv_id, harness="codex", mode="dispatch", cwd=str(store.repo_root),
        status="running", pid=pid, created_at=now, updated_at=now,
    )
    store.save_conversation(conv)
    return conv


def user_roles(text):
    path = Path.home() / ".trio-mcp" / "roles.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")


def mcp_call(name, **arguments):
    response = asyncio.run(mcp.call_tool(name, arguments))
    assert not response.is_error
    return json.loads(response.content[0].text)


def wait_for_worker(store, conv_id):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        conv = runner.refresh_worker_status(store, store.get_conversation(conv_id))
        if conv.status not in {"queued", "running"}:
            return conv
        time.sleep(0.05)
    worker_log = store.logs_dir / f"{conv_id}.worker.log"
    pytest.fail(f"Worker {conv_id} did not finish. Worker log: {worker_log.read_text(encoding='utf-8')}")


def test_mode_defaults_merge_user_and_repo(store, isolated_home):
    user_config = isolated_home / ".trio-mcp" / "roles.toml"
    user_config.parent.mkdir()
    user_config.write_text(
        'sync_wait_sec = 12\nauto_gc = false\n[ask.agy]\neffort = "high"\ntimeout_sec = 44\n', encoding="utf-8"
    )
    store.init_workspace()
    (store.trio_dir / "roles.toml").write_text(
        '[ask.agy]\nmodel = "repo-model"\ntimeout_sec = 55\n[dispatch.codex]\neffort = "medium"\n', encoding="utf-8"
    )

    settings = load_settings(store.repo_root)
    preset = run_defaults(settings, "ask", "agy")
    assert (preset.model, preset.effort, preset.timeout_sec) == ("repo-model", "high", 55)
    assert run_defaults(settings, "dispatch", "codex").effort == "medium"
    assert sync_wait_seconds(settings) == 12
    assert not auto_gc_enabled(settings)
    assert run_defaults(load_settings(isolated_home), "ask", "agy").timeout_sec == 44
    assert run_defaults(load_settings(isolated_home), "dispatch", "codex").effort is None
    assert sync_wait_seconds({}) == 0
    assert sync_wait_seconds({"sync_wait_sec": 240}) == 240
    assert sync_wait_seconds({"sync_wait_sec": 900}) == 300


def test_role_defaults_and_configured_waits(store):
    assert config.SUPPORTED_HARNESSES == ("codex", "claude", "agy")
    assert config.dispatch_wait_seconds({}) == 0
    assert config.dispatch_wait_seconds({"dispatch_wait_sec": 1234}) == 300
    for key, reader in (("dispatch_wait_sec", config.dispatch_wait_seconds), ("sync_wait_sec", sync_wait_seconds)):
        assert reader({key: 0}) == 0
        for value in (-1, False, 2.5):
            with pytest.raises(ValueError, match=key):
                reader({key: value})
    assert config.resolve_route({}, "design") == config.ResolvedRoute(
        "design", "agy", "ask", "claude-opus-5-5-high", None, 900,
    )
    assert config.role_profiles({})["second_opinion"] == {
        "backend": "agy", "model": "gemini-4-neon-high", "effort": None, "timeout_sec": 900, "enabled": True,
    }
    for role, mode in (("technical", "ask"), ("review", "review"), ("implementation", "dispatch")):
        assert config.resolve_route({}, role) == config.ResolvedRoute(role, "codex", mode, None, None, 1800)
        settings = {mode: {"codex": {"model": "custom", "effort": "medium", "timeout_sec": 93}}}
        assert config.resolve_route(settings, role) == config.ResolvedRoute(role, "codex", mode, "custom", "medium", 93)


@pytest.mark.parametrize("suffix", ["low", "medium", "high", "xhigh", "max"])
def test_role_effort_qualified_agy_model_never_inherits_generic_effort(store, suffix):
    user_roles('[ask.agy]\neffort = "high"\n[roles.design]\ntimeout_sec = 45\n')
    store.init_workspace()
    repo = store.trio_dir / "roles.toml"
    repo.write_text(f'[roles.design]\nmodel = "custom-{suffix}"\n', encoding="utf-8")
    route = config.resolve_route(load_settings(store.repo_root), "design")
    assert (route.model, route.effort, route.timeout_sec) == (f"custom-{suffix}", None, 45)
    repo.write_text(f'[roles.design]\nmodel = "custom-{suffix}"\neffort = "low"\n', encoding="utf-8")
    assert config.resolve_route(load_settings(store.repo_root), "design").effort == "low"
    repo.write_text('[roles.design]\nmodel = "plain"\n', encoding="utf-8")
    assert config.resolve_route(load_settings(store.repo_root), "design").effort == "high"


@pytest.mark.parametrize("section,setting", [
    ("design", 'backend = "claude"'), ("implementation", 'backend = "agy"'),
    ("review", 'backend = "claude"'), ("technical", "enabled = false"),
    ("second_opinion", "enabled = true"), ("design", "allow_design_doc = true"),
])
def test_repo_cannot_override_role_policy(store, section, setting):
    user_roles("[roles.design]\nallow_design_doc = false\n")
    store.trio_dir.mkdir()
    (store.trio_dir / "roles.toml").write_text(f"[roles.{section}]\n{setting}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="user roles.toml"):
        load_settings(store.repo_root)
    result = mcp_call("trio_ask", task="technical", prompt="test", repo_path=str(store.repo_root))
    assert result["error_code"] == "invalid_argument" and not store.db_path.exists()


@pytest.mark.parametrize("section,setting", [
    ("review", 'backend = "unknown"'), ("technical", 'backend = "invalid"'), ("design", "enable = true"),
    ("design", 'enabled = "false"'), ("technical", "allow_design_doc = true"),
    ("technical", "timeout_sec = 0"), ("design", 'timeout_sec = "42"'), ("unknown", "enabled = true"),
])
def test_user_role_validation_is_strict(store, section, setting):
    user_roles(f"[roles.{section}]\n{setting}\n")
    with pytest.raises(ValueError):
        load_settings(store.repo_root)


def test_workspace_sets_gitignore_and_keeps_existing_contents(store):
    store.init_workspace()
    ignore_file = store.trio_dir / ".gitignore"
    assert ignore_file.read_bytes() == b"*\n"
    (store.logs_dir / "example.log").write_text("internal", encoding="utf-8")
    assert git(store.repo_root, "status", "--porcelain").stdout == ""

    ignore_file.write_bytes(b"*\n# user comment\n")
    TrioStore(store.repo_root).init_workspace()
    assert ignore_file.read_bytes() == b"*\n# user comment\n"


def test_warm_store_initialization_and_explicit_init_skip_sqlite(store):
    store.init_workspace()
    with (
        patch.object(TrioStore, "init_workspace", side_effect=AssertionError("redundant setup")),
        patch.object(sqlite3, "connect", side_effect=AssertionError("warm init opened SQLite")),
    ):
        for _ in range(3):
            reopened = TrioStore(store.repo_root)
            reopened._ensure_initialized()
            assert reopened._initialized

    with patch.object(store, "_connect", wraps=store._connect) as connect:
        store.init_workspace()
    assert connect.call_count == 0


@pytest.mark.parametrize("missing", [".gitignore", "logs"])
def test_warm_store_repairs_missing_workspace_files(store, missing):
    store.init_workspace()
    path = store.trio_dir / missing
    path.rmdir() if path.is_dir() else path.unlink()
    reopened = TrioStore(store.repo_root)
    with patch.object(reopened, "init_workspace", wraps=reopened.init_workspace) as initialize:
        reopened._ensure_initialized()
    assert initialize.call_count == 1 and path.exists()


@pytest.mark.parametrize("replacement", ["replace", "overwrite"])
def test_warm_store_migrates_legacy_database_replaced_at_same_path(store, tmp_path, monkeypatch, replacement):
    store.init_workspace()
    before = store.db_path.stat()
    legacy = tmp_path / "legacy.db"
    with closing(sqlite3.connect(legacy)) as conn, conn:
        conn.executescript(
            "CREATE TABLE review_rounds (diff_hash TEXT PRIMARY KEY, revise_count INTEGER, updated_at TEXT);"
            "INSERT INTO review_rounds VALUES ('legacy', 1, 'then');"
        )
    if replacement == "replace":
        legacy.replace(store.db_path)
    else:
        store.db_path.write_bytes(legacy.read_bytes())
    os.utime(store.db_path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    if replacement == "overwrite":
        # Exercise platforms/filesystems that preserve or reuse identity and creation time.
        stat = store.db_path.stat()
        monkeypatch.setitem(store_module._INITIALIZED_DBS, store.db_path, (stat.st_dev, stat.st_ino, stat.st_ctime_ns))

    reopened = TrioStore(store.repo_root)
    with patch.object(reopened, "init_workspace", wraps=reopened.init_workspace) as initialize:
        assert reopened.list_conversations() == []
    assert initialize.call_count == 1
    with closing(sqlite3.connect(store.db_path)) as conn:
        assert conn.execute("SELECT diff_hash FROM review_rounds").fetchone()[0] == "legacy"
        assert "applied_at" in {column[1] for column in conn.execute("PRAGMA table_info(conversations)")}


def test_legacy_sqlite_schema_migrates_without_losing_records(store):
    store.trio_dir.mkdir()
    with sqlite3.connect(store.db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE conversations (
                conv_id TEXT PRIMARY KEY, harness TEXT NOT NULL, mode TEXT NOT NULL,
                remote_session_id TEXT, cwd TEXT NOT NULL, worktree_path TEXT, branch_name TEXT,
                clean_context INTEGER NOT NULL DEFAULT 0, turn_count INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'active', pid INTEGER, last_summary TEXT NOT NULL DEFAULT '',
                last_response TEXT NOT NULL DEFAULT '', diff_stat TEXT NOT NULL DEFAULT '',
                diff_excerpt TEXT NOT NULL DEFAULT '', error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE review_rounds (
                diff_hash TEXT PRIMARY KEY, revise_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL
            );
            INSERT INTO review_rounds VALUES ('legacy-hash', 1, 'then');
            """
        )
        conn.execute(
            "INSERT INTO conversations (conv_id, harness, mode, cwd, remote_session_id, created_at, updated_at) "
            "VALUES ('old', 'codex', 'ask', ?, 'old-session', 'then', 'then')",
            (str(store.repo_root),),
        )

    before = store.db_path.read_bytes()
    status = mcp_call("trio_status", conv_id="old", repo_path=str(store.repo_root), full=True)
    assert status["resumable"] and "remote_session_id" not in status
    assert store.db_path.read_bytes() == before
    assert list(store.trio_dir.iterdir()) == [store.db_path]

    conv = store.get_conversation("old")
    assert conv.remote_session_id == "old-session" and conv.role is conv.peer is None
    assert (conv.effort, conv.model, conv.timeout_sec, conv.base_sha) == (None, None, None, None)
    assert conv.applied_at is conv.applied_patch_hash is None
    with closing(sqlite3.connect(store.db_path)) as conn:
        assert {"role", "applied_at", "applied_patch_hash"} <= {column[1] for column in conn.execute("PRAGMA table_info(conversations)")}
    result = relay.reply_peer(store, conv_id="old", message="Continue", adapter_override=FakeAdapter())
    assert result.conversation.effort is None
    assert result.conversation.timeout_sec == 1800
    reopened = TrioStore(store.repo_root)
    assert reopened.get_conversation("old").turn_count == 2


def test_ask_and_reply_reuse_scratch_session_and_persist_overrides(store):
    seen_contents = []
    adapter = FakeAdapter("agy", edit=lambda cwd: seen_contents.append(list(cwd.iterdir())))
    adapter.prepare_cwd = agy.AgyAdapter().prepare_cwd
    out = relay.ask_peer(
        store, prompt="Suggest ideas", to="agy", model="first-model", effort="low", timeout_sec=48, adapter_override=adapter
    )
    conv = TrioStore(store.repo_root).get_conversation(out.conversation.conv_id)
    scratch = Path(conv.cwd)
    assert scratch.parent == store.scratch_ctx_dir
    assert Path(conv.cwd).parent == store.scratch_ctx_dir and seen_contents == [[]]
    assert (conv.model, conv.effort, conv.timeout_sec, conv.remote_session_id) == (
        "first-model", "low", 48, "agy-session"
    )
    assert adapter.calls[0]["sandbox"] == "read-only"
    assert adapter.calls[0]["session_id"] is None
    assert git(store.repo_root, "status", "--porcelain").stdout == ""

    relay.reply_peer(store, conv_id=conv.conv_id, message="Continue", adapter_override=adapter)
    assert adapter.calls[-1]["cwd"] == scratch
    assert [adapter.calls[-1][key] for key in ("model", "effort", "timeout_sec", "session_id")] == [
        "first-model", "low", 48, "agy-session"
    ]
    relay.reply_peer(
        store, conv_id=conv.conv_id, message="Try again", model="override", effort="high", timeout_sec=90,
        adapter_override=adapter,
    )
    reopened = TrioStore(store.repo_root)
    last = relay.reply_peer(reopened, conv_id=conv.conv_id, message="Continue again", adapter_override=adapter)
    assert [adapter.calls[-1][key] for key in ("model", "effort", "timeout_sec", "session_id")] == [
        "override", "high", 90, "agy-session"
    ]
    assert last.conversation.turn_count == 4
    assert seen_contents == [[], [], [], []]
    scratch.rmdir()
    with pytest.raises(RuntimeError, match="Working directory .* no longer exists"):
        relay.reply_peer(store, conv_id=conv.conv_id, message="Missing", adapter_override=adapter)


def test_sync_dispatch_diff_includes_committed_worker_changes(store):
    adapter = FakeAdapter(edit=commit_edit)
    outcome = relay.dispatch_peer(store, prompt="Make an edit", adapter_override=adapter)
    conv = store.get_conversation(outcome.conversation.conv_id)
    assert conv.base_sha == git(store.repo_root, "rev-parse", "HEAD").stdout.strip()
    assert conv.cwd == conv.worktree_path
    assert Path(conv.cwd).parent == store.worktrees_dir
    assert conv.status == "done"
    assert adapter.calls[0]["sandbox"] == "workspace-write"
    assert git(Path(conv.cwd), "status", "--porcelain").stdout == ""
    assert git(store.repo_root, "status", "--porcelain").stdout == ""
    assert "tracked.txt" in conv.diff_stat
    assert "+committed worker edit" in outcome.diff_excerpt
    assert "+committed worker edit" in delivery.get_worktree_diff(store, conv.conv_id)[2]

    followup = FakeAdapter()
    replied = relay.reply_peer(store, conv_id=conv.conv_id, message="Explain the edit", adapter_override=followup)
    assert "+committed worker edit" in replied.diff_excerpt
    assert followup.calls[0]["effort"] is None
    reviewer = FakeAdapter(response="**PASS**")
    assert relay.review_diff(store, target_conv_id=conv.conv_id, adapter_override=reviewer).verdict == "PASS"
    assert "+committed worker edit" in reviewer.calls[0]["prompt"]


def test_git_diff_truncates_and_previews_nested_untracked_files(store):
    repo = store.repo_root
    untracked = repo / "nested folder"
    untracked.mkdir()
    (untracked / "extra note.txt").write_text("untracked preview", encoding="utf-8")
    assert "untracked preview" in delivery.capture_git_diff(repo)[1]
    (repo / "tracked.txt").write_text("x" * 20000, encoding="utf-8")
    stat, excerpt = delivery.capture_git_diff(repo)
    assert "tracked.txt" in stat
    assert len(excerpt) == 16000
    assert "[TRUNCATED diff from " in excerpt


def test_git_diff_handles_unborn_head(tmp_path):
    git(tmp_path, "init")
    (tmp_path / "staged.txt").write_text("first edit", encoding="utf-8")
    git(tmp_path, "add", "staged.txt")
    stat, excerpt = delivery.capture_git_diff(tmp_path)
    assert "staged.txt" in stat
    assert "+first edit" in excerpt


@pytest.mark.parametrize("dirty,committed", [(True, False), (False, True), (True, True), (False, False)])
def test_cleanup_protects_worktree_and_branch(store, dirty, committed):
    def edit(cwd):
        if committed:
            commit_edit(cwd)
        if dirty:
            (cwd / "unfinished.txt").write_text("unsaved work", encoding="utf-8")

    conv = relay.dispatch_peer(store, prompt="Edit", adapter_override=FakeAdapter(edit=edit)).conversation
    result = relay.cleanup_worktree(store, conv.conv_id)
    if dirty or committed:
        assert not result["cleaned"]
        assert result["dirty_files"] == (["unfinished.txt"] if dirty else [])
        assert result["ahead_commits"] == int(committed)
        assert "force=True" in result["hint"]
        assert Path(conv.cwd).is_dir()
        assert store.get_conversation(conv.conv_id).status == "done"
        result = relay.cleanup_worktree(store, conv.conv_id, force=True)
    assert result["cleaned"] and result["removed_worktree"] and result["deleted_branch"]
    assert not Path(conv.cwd).exists()
    assert git(store.repo_root, "show-ref", "--verify", f"refs/heads/{conv.branch_name}", check=False).returncode
    assert store.get_conversation(conv.conv_id).cleaned


@pytest.mark.parametrize(
    "response,verdict",
    [
        ("Here are my findings.\nVerdict: PASS", "PASS"),
        ("\n \n  **REVISE**\nPASS after edits", "REVISE"),
        ("\nPASS: details", "PASS"),
        ("Findings\nPASS after edits", "UNKNOWN"),
        ("Bypass these notes.\n### \x60PASS\x60", "UNKNOWN"),
        ("PASSABLE", "UNKNOWN"),
        ("Verdict: PASS or REVISE", "UNKNOWN"),
        ("", "UNKNOWN"),
    ],
)
def test_parse_review_verdict(response, verdict):
    assert review.parse_review_verdict(response) == verdict


@pytest.mark.parametrize("harness", ["claude", "agy"])
def test_windows_direct_write_warns_by_default(store, inline_worker, harness):
    user_roles(f'[roles.implementation]\nbackend = "{harness}"')
    adapter = FakeAdapter(harness)
    windows = SimpleNamespace(**{**vars(os), "name": "nt"})
    with patch.object(delivery, "os", windows), patch.object(runner, "get_adapter", return_value=adapter):
        result = mcp_call("trio_dispatch", prompt="Edit", repo_path=str(store.repo_root))
    assert result["status"] == "done"
    warning = f"{harness} has no OS write sandbox on Windows; review the worker diff before applying it"
    assert result["warnings"] == [warning]
    status = mcp_call("trio_status", conv_id=result["conv_id"], repo_path=str(store.repo_root))
    assert status["warnings"] == [warning]
    assert adapter.calls[0]["sandbox"] == "workspace-write"


def test_worker_and_orphan_pid_detection(store):
    store.init_workspace()
    save_running(store, "wrk_missing_job", pid=os.getpid())
    rc = worker.run_background_job(store.repo_root, "wrk_missing_job", store.logs_dir / "missing.json")
    assert rc == 1
    failed_conv = store.get_conversation("wrk_missing_job")
    assert failed_conv.status == "failed"
    assert failed_conv.error

    job_file = store.logs_dir / "wrk_good.job.json"
    job_file.write_text(
        json.dumps(
            {
                "harness": "codex",
                "prompt": "Run background task",
                "cwd": str(store.repo_root),
                "worktree_path": None,
                "model": None,
                "effort": "high",
                "timeout_sec": 60,
                "run_id": "dispatch_wrk_good",
            }
        ),
        encoding="utf-8",
    )
    good = save_running(store, "wrk_good", pid=os.getpid())
    good.run_id = "dispatch_wrk_good"
    store.save_conversation(good)
    assert worker.run_background_job(store.repo_root, "wrk_good", job_file, adapter_override=FakeAdapter()) == 0
    assert store.get_conversation("wrk_good").status == "done"

    # Spawn a short-lived process, wait for it to exit, then verify orphan detection marks it failed.
    dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_proc.wait(timeout=10)
    save_running(store, "wrk_orphan", pid=dead_proc.pid)
    refreshed = runner.refresh_worker_status(store, store.get_conversation("wrk_orphan"))
    assert refreshed.status == "failed"
    assert "orphaned" in (refreshed.error or "").lower()


@pytest.mark.parametrize("via", ["relay", "cli_json", "cli_text"])
def test_cancel_conversation_stops_worker_tree_and_persists_outcome(store, via):
    marker = store.repo_root / "child.pid"
    code = (
        "import os, subprocess, sys, time; from pathlib import Path; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "start_new_session=os.name != 'nt'); "
        "marker = Path(sys.argv[1]); pending = marker.with_suffix('.tmp'); "
        "pending.write_text(str(child.pid)); pending.replace(marker); time.sleep(60)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(marker)],
        start_new_session=os.name != "nt", creationflags=CREATE_NO_WINDOW,
    )
    child_pid = None
    try:
        deadline = time.monotonic() + 5
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.01)
        child_pid = int(marker.read_text())
        conv = save_running(store, "wrk_cancel", proc.pid)
        conv.run_id = f"dispatch_{conv.conv_id}"
        store.save_conversation(conv)
        temp = Path(runner._worker_temp_env(store, conv.conv_id)["TMP"])
        (temp / "worker.tmp").write_text("temporary output")
        job_file = store.logs_dir / f"{conv.conv_id}.job.json"
        job_file.write_text(json.dumps({"prompt": "Original task", "status": "running"}), encoding="utf-8")

        if via == "relay":
            cancelled = runner.cancel_conversation(store, conv.conv_id)
            assert cancelled.error_code == "cancelled"
        else:
            args = ["cancel", conv.conv_id, "--repo", str(store.repo_root)]
            result = CliRunner().invoke(cli.app, args + (["--json"] if via == "cli_json" else []))
            assert result.exit_code == 0, result.output
            if via == "cli_json":
                assert json.loads(result.output)["error_code"] == "cancelled"
            else:
                assert "Cancelled by user" in result.output

        assert not runner.is_pid_alive(proc.pid)
        deadline = time.monotonic() + 5
        while runner.is_pid_alive(child_pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not runner.is_pid_alive(child_pid)
        cancelled = store.get_conversation(conv.conv_id)
        assert cancelled.status == "failed" and cancelled.error_code == "cancelled"
        assert cancelled.error == cancelled.last_summary == "Cancelled by user"
        assert store.response_path(conv.conv_id).read_text(encoding="utf-8") == "Cancelled by user"
        assert not temp.exists()
        log = (store.logs_dir / f"{conv.conv_id}.worker.log").read_text(encoding="utf-8")
        assert log.startswith("FAILED ") and log.rstrip().endswith("Cancelled by user")
        payload = json.loads(job_file.read_text(encoding="utf-8"))
        assert payload["status"] == "failed" and payload["prompt"] == "Original task"
        with pytest.raises(ValueError, match="not in progress"):
            runner.cancel_conversation(store, conv.conv_id)
    finally:
        if child_pid is None and marker.is_file():
            child_pid = int(marker.read_text())
        if child_pid is not None and runner.is_pid_alive(child_pid):
            os.kill(child_pid, signal.SIGTERM)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


@pytest.mark.parametrize("status", ["done", "failed", "timeout"])
def test_cancel_refuses_terminal_conversations(store, status):
    conv = save_running(store, "wrk_terminal")
    conv.status = status
    store.save_conversation(conv)
    with patch.object(runner, "_terminate_process_by_pid") as terminate:
        with pytest.raises(ValueError, match="not in progress"):
            runner.cancel_conversation(store, conv.conv_id)
    terminate.assert_not_called()
    result = CliRunner().invoke(cli.app, ["cancel", conv.conv_id, "--repo", str(store.repo_root), "--json"])
    assert result.exit_code == 1 and "not in progress" in json.loads(result.output)["error"]
    assert store.get_conversation(conv.conv_id).status == status


def test_cancel_queued_worker_cannot_restart_after_cancellation(store, detached_worker):
    conv = relay.ask_peer(store, prompt="Queued task", background=True).conversation
    conv.pid = None
    # Use a queued row with no launched process, as during the launch handoff.
    with store._write_connection() as conn:
        conn.execute("UPDATE conversations SET pid = NULL WHERE conv_id = ?", (conv.conv_id,))
    cancelled = runner.cancel_conversation(store, conv.conv_id)
    adapter = FakeAdapter()
    assert worker.run_background_job(store.repo_root, conv.conv_id, detached_worker[conv.conv_id], adapter) == 1
    assert not adapter.calls
    assert store.get_conversation(conv.conv_id).error_code == cancelled.error_code == "cancelled"


def test_cli_cancel_unknown_id(store):
    result = CliRunner().invoke(cli.app, ["cancel", "missing", "--repo", str(store.repo_root), "--json"])
    assert result.exit_code == 1 and "Unknown conversation" in json.loads(result.output)["error"]


def test_cancel_posix_includes_descendants_in_separate_process_groups(monkeypatch):
    signals = []
    groups = []
    posix = SimpleNamespace(**vars(os))
    posix.name = "posix"
    posix.getpgid = lambda pid: 200_002 if pid == 200_003 else pid
    posix.kill = lambda pid, sig: signals.append((pid, sig))
    posix.killpg = lambda pid, sig: groups.append((pid, sig))
    monkeypatch.setattr(runner, "os", posix)
    monkeypatch.setattr(runner, "signal", SimpleNamespace(SIGKILL=9))
    monkeypatch.setattr(runner, "is_pid_alive", lambda pid: False)
    with patch.object(runner.subprocess, "run", return_value=SimpleNamespace(
        stdout=b"200001 1\n200002 200001\n200003 200002\n200004 1\n",
    )):
        runner._terminate_process_by_pid(200_001)
    assert signals == [(200_003, 9)]
    assert groups == [(200_002, 9), (200_001, 9)]


@pytest.fixture
def detached_worker(monkeypatch):
    jobs = {}

    def launch(argv, **kwargs):
        assert argv[:4] == [sys.executable, "-P", "-m", "trio_mcp.worker"]
        if os.name == "nt":
            assert kwargs["creationflags"] == subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        else:
            assert kwargs["start_new_session"]
        conv_id = argv[-2]
        job_file = Path(argv[-1])
        tmp = Path(argv[-3]) / ".trio" / "tmp" / conv_id
        assert tmp.is_dir()
        assert all(kwargs["env"][name] == str(tmp) for name in ("TMP", "TEMP", "TMPDIR"))
        jobs[conv_id] = job_file
        return SimpleNamespace(pid=os.getpid())

    subprocess_stub = SimpleNamespace(**vars(subprocess))
    subprocess_stub.Popen = launch
    monkeypatch.setattr(runner, "subprocess", subprocess_stub)
    monkeypatch.setattr(worker, "start_auto_gc", lambda repo: None)
    return jobs


@pytest.fixture
def inline_worker(detached_worker, monkeypatch):
    launch = runner.subprocess.Popen

    def run_inline(argv, **kwargs):
        process = launch(argv, **kwargs)
        repo, conv_id, job = argv[-3:]
        current_store = TrioStore(Path(repo))
        current_store.set_worker_pid(conv_id, current_store.get_conversation(conv_id).run_id, process.pid)
        worker.run_background_job(Path(repo), conv_id, Path(job))
        return process

    monkeypatch.setattr(runner.subprocess, "Popen", run_inline)


def test_background_ask_runs_read_only_with_timeout(store, detached_worker):
    adapter = FakeAdapter("claude")
    out = relay.ask_peer(store, prompt="Read this", to="claude", background=True, timeout_sec=420)
    conv = out.conversation
    assert (conv.status, conv.pid, out.turn) == ("queued", os.getpid(), None)
    job = detached_worker[conv.conv_id]
    payload = json.loads(job.read_text(encoding="utf-8"))
    assert (payload["sandbox"], payload["timeout_sec"], payload["run_id"]) == ("read-only", 420, conv.run_id)

    assert worker.run_background_job(store.repo_root, conv.conv_id, job, adapter_override=adapter) == 0
    done = store.get_conversation(conv.conv_id)
    assert (done.status, done.remote_session_id, done.last_response) == ("done", "claude-session", adapter.response)
    assert adapter.calls[0]["sandbox"] == "read-only"
    assert adapter.calls[0]["timeout_sec"] == 420


@pytest.mark.parametrize("background", [False, True])
def test_agy_empty_success_exposes_exit_code_and_both_streams(store, detached_worker, background, request):
    events = [
        {"event": "step_update", "step_update": {
            "step_type": "agent_response", "step_index": 1, "text_delta": "Earlier progress only.",
        }},
        {"event": "result", "result": {
            "status": "SUCCESS", "response": "", "conversation_id": "agy-remote",
            "denied_actions": [{"action": "write_file", "display_name": "Edit"}],
        }},
    ]
    stdout = "truncated prefix " + "a" * 2000 + "\n" + "\n".join(json.dumps(event) for event in events)
    stderr = 'jetski: no output produced; "write_file" was auto-denied.'
    helper = f"import sys; print({stdout!r}); print({stderr!r}, file=sys.stderr)"

    def run(*, argv, **kwargs):
        prompt = next(arg for arg in argv if arg.startswith("-p="))
        assert '读这篇论文 "A"。\n查全文' in prompt
        assert "search_web and read_url_content" in prompt
        assert "--sandbox" in argv
        scratch = kwargs["cwd"]
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert settings == {"permissions": {"allow": [f"write_file({scratch.as_posix()})"]}}
        assert scratch.parent == store.scratch_ctx_dir
        assert kwargs["extra_env"] == dict.fromkeys(("TMP", "TEMP", "TMPDIR"), str(scratch))
        assert scratch.as_posix() in prompt
        agy_log = Path(argv[argv.index("--log-file") + 1])
        assert agy_log.parent == store.logs_dir
        agy_log.write_text("Preserved CLI diagnostic", encoding="utf-8")
        return run_cli_subprocess(argv=[sys.executable, "-c", helper], **kwargs)

    if not background:
        request.getfixturevalue("inline_worker")
    repo_path = str(store.repo_root)
    with (
        patch.object(agy, "find_agy_binary", return_value="agy"),
        patch.object(agy, "run_cli_subprocess", side_effect=run),
    ):
        asked = mcp_call(
            "trio_ask", task="design", repo_path=repo_path, prompt='读这篇论文 "A"。\n查全文',
        )
        conv_id = asked["conv_id"]
        if background:
            job = detached_worker[conv_id]
            assert worker.run_background_job(store.repo_root, conv_id, job) == 1
            assert json.loads(job.read_text(encoding="utf-8"))["status"] == "failed"
        else:
            assert (asked["status"], asked["error_code"]) == ("failed", "empty_response")

    status = mcp_call("trio_status", conv_id=conv_id, repo_path=repo_path, full=True)
    assert (status["status"], status["error_code"], status.get("last_response", "")) == ("failed", "empty_response", "")
    assert store.get_conversation(conv_id).remote_session_id == "agy-remote" and status["resumable"]
    for diagnostic in (status["error"], status["log_tail"]):
        assert "exit code 0" in diagnostic
        assert '"status": "SUCCESS", "response": ""' in diagnostic
        assert stderr in diagnostic
        assert "truncated prefix" not in diagnostic
        assert "agy denied_actions: write_file" in diagnostic
        assert "agy CLI log: " in diagnostic
    agy_log = store.logs_dir / f"ask_{conv_id}.agy.log"
    assert str(agy_log) in status["error"]
    assert agy_log.read_text(encoding="utf-8") == "Preserved CLI diagnostic"


@pytest.mark.parametrize("worktree", [False, True])
@pytest.mark.parametrize("has_edit", [False, True])
def test_dispatch_empty_response_requires_a_diff(store, inline_worker, worktree, has_edit):
    (store.repo_root / "tracked.txt").write_text("Pre-existing edit\n", encoding="utf-8")

    def edit(cwd):
        (cwd / "tracked.txt").write_text("Worker edit\n", encoding="utf-8")

    adapter = FakeAdapter(response=" \n\t", edit=edit if has_edit else None)
    repo_path = str(store.repo_root)
    with patch("trio_mcp.runner.get_adapter", return_value=adapter):
        result = mcp_call(
            "trio_dispatch", prompt="Edit", worktree=worktree, repo_path=repo_path,
        )
    status = mcp_call("trio_status", conv_id=result["conv_id"], repo_path=repo_path, full=True)
    assert store.get_conversation(result["conv_id"]).diff_status == ("changed" if has_edit else "clean")
    warned = any(warning.startswith("empty_response_unverified") for warning in result.get("warnings", []))
    assert warned == (not worktree)
    if has_edit:
        assert (result["status"], result.get("error_code"), status["changed_paths"]) == ("done", None, ["tracked.txt"])
        retry = mcp_call("trio_reply", conv_id=result["conv_id"], repo_path=repo_path)
        assert retry.get("error_code") == "invalid_argument"
    elif not worktree:
        assert (result["status"], result.get("error_code"), status.get("changed_paths", [])) == ("done", None, [])
    else:
        assert (result["status"], result.get("error_code"), status.get("changed_paths", [])) == ("failed", "empty_response", [])


@pytest.mark.parametrize("edit", ["ignored", "index"])
def test_in_place_empty_response_keeps_diagnostics_and_blocks_retry(store, inline_worker, edit):
    repo = store.repo_root
    (repo / ".git/info/exclude").write_text("local.ignored\n", encoding="utf-8")
    stdout = store.trio_dir / "captured.stdout"
    stderr = store.trio_dir / "captured.stderr"
    turn = TurnResult(
        adapter_name="codex", ok=True, returncode=0, stdout_log=str(stdout), stderr_log=str(stderr),
    )

    def run(**kwargs):
        if edit == "ignored":
            (repo / "local.ignored").write_text("ignored work\n", encoding="utf-8")
        else:
            stage_index_only_edit(repo)
        stdout.write_text("stdout marker\n", encoding="utf-8")
        stderr.write_text("stderr marker\n", encoding="utf-8")
        return turn

    adapter = FakeAdapter()
    with (
        patch("trio_mcp.runner.get_adapter", return_value=adapter),
        patch.object(adapter, "run_turn", side_effect=run) as run_turn,
    ):
        result = mcp_call("trio_dispatch", prompt="Edit", worktree=False, repo_path=str(repo))
        status = mcp_call("trio_status", conv_id=result["conv_id"], repo_path=str(repo), full=True)
        retried = mcp_call("trio_reply", conv_id=result["conv_id"], repo_path=str(repo))
    assert (result["status"], result.get("error_code"), store.get_conversation(result["conv_id"]).diff_status) == ("done", None, "clean")
    assert status["warnings"] == result["warnings"] and "changed_paths" not in status
    diagnostic = status["log_tail"]
    assert diagnostic in result["warnings"] and diagnostic.startswith("empty_response_unverified")
    assert all(text in diagnostic for text in ("exit code 0", "stdout marker", "stderr marker"))
    assert retried["error_code"] == "invalid_argument" and "Inspect the checkout" in retried["error"]
    assert run_turn.call_count == 1


def test_worktree_index_only_change_counts_as_output(store):
    out = relay.dispatch_peer(store, prompt="Stage", adapter_override=FakeAdapter(response="", edit=stage_index_only_edit))
    conv = out.conversation
    assert (conv.status, conv.error_code, conv.diff_status) == ("done", None, "changed")
    assert conv.changed_paths == ["tracked.txt"]
    assert conv.diff_stat == conv.diff_excerpt == ""


@pytest.mark.parametrize("locked_when", ["before", "after"])
def test_dispatch_does_not_fail_on_empty_response_when_diff_is_unknown(store, inline_worker, monkeypatch, locked_when):
    tracked = store.repo_root / "tracked.txt"
    edited = False
    original_open = Path.open

    def edit(cwd):
        nonlocal edited
        (cwd / "tracked.txt").write_text("real change\n", encoding="utf-8")
        edited = True

    def open_with_lock(path, mode="r", *args, **kwargs):
        if path == tracked and mode == "rb" and edited == (locked_when == "after"):
            raise PermissionError("simulated locked tracked file")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_with_lock)
    adapter = FakeAdapter(response="", edit=edit)
    repo_path = str(store.repo_root)
    with patch("trio_mcp.runner.get_adapter", return_value=adapter):
        result = mcp_call(
            "trio_dispatch", prompt="Edit", worktree=False, repo_path=repo_path,
        )
    assert tracked.read_text(encoding="utf-8") == "real change\n"
    assert (result["status"], result.get("error_code")) == ("done", None)
    status = mcp_call("trio_status", conv_id=result["conv_id"], repo_path=repo_path, full=True)
    assert store.get_conversation(result["conv_id"]).diff_status == "unknown"
    assert any("Could not determine dispatch diff" in warning for warning in status["warnings"])


def test_short_nonempty_ask_response_is_successful(store):
    outcome = relay.ask_peer(store, prompt="Confirm", adapter_override=FakeAdapter(response="好"))
    assert (outcome.conversation.status, outcome.conversation.last_response) == ("done", "好")


@pytest.mark.parametrize("mode,sandbox", [("ask", "read-only"), ("dispatch", "workspace-write")])
def test_background_reply_resumes_session(store, detached_worker, mode, sandbox):
    adapter = FakeAdapter("codex")
    start = relay.ask_peer if mode == "ask" else relay.dispatch_peer
    first = start(store, prompt="Start", timeout_sec=40, adapter_override=adapter).conversation
    launched = relay.reply_peer(store, conv_id=first.conv_id, message="Continue", background=True).conversation
    assert (launched.mode, launched.status, launched.turn_count) == (mode, "queued", 1)
    with pytest.raises(RuntimeError, match="still running"):
        relay.reply_peer(store, conv_id=first.conv_id, message="Wait", background=True)

    job = detached_worker[first.conv_id]
    assert worker.run_background_job(store.repo_root, first.conv_id, job, adapter_override=adapter) == 0
    assert adapter.calls[-1]["session_id"] == first.remote_session_id
    assert adapter.calls[-1]["sandbox"] == sandbox
    assert adapter.calls[-1]["timeout_sec"] == 40
    done = store.get_conversation(first.conv_id)
    assert (done.mode, done.status, done.turn_count, done.run_id) == (mode, "done", 2, launched.run_id)


def test_background_review_persists_verdict(store, detached_worker):
    target = relay.dispatch_peer(store, prompt="Edit", adapter_override=FakeAdapter(edit=commit_edit)).conversation
    for verdict in ("REVISE", "REVISE", "PASS"):
        adapter = FakeAdapter(response=f"Verdict: **{verdict}**")
        launched = relay.review_diff(store, target_conv_id=target.conv_id, background=True).conversation
        assert launched.status == "queued" and launched.verdict is None
        job = detached_worker[launched.conv_id]
        assert worker.run_background_job(store.repo_root, launched.conv_id, job, adapter_override=adapter) == 0
        done = store.get_conversation(launched.conv_id)
        assert (done.status, done.verdict, done.last_response) == (
            "done", verdict, adapter.response,
        )
        assert "+committed worker edit" in done.diff_excerpt
        assert adapter.calls[0]["sandbox"] == "read-only"


def test_status_waits_for_completion(store, detached_worker, monkeypatch):
    repo_path = str(store.repo_root)
    asked = mcp_call("trio_ask", task="technical", prompt="Read this", repo_path=repo_path)
    assert asked["status"] == "running" and "wait_cmd" not in asked
    conv_id = asked["conv_id"]
    job = detached_worker[conv_id]
    clock = 0
    def sleep(seconds):
        nonlocal clock
        clock += seconds
        assert worker.run_background_job(
            store.repo_root, conv_id, job, adapter_override=FakeAdapter()
        ) == 0

    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: clock, sleep=sleep))
    status = mcp_call("trio_status", conv_id=conv_id, repo_path=repo_path, wait_sec=2, full=True)
    assert clock == 1
    assert status["status"] == "done"
    assert "log_tail" not in status
    assert store.get_conversation(conv_id).timeout_sec == 1800


@pytest.mark.parametrize("finishes", [False, True])
def test_mcp_ask_waits_for_the_detached_worker(store, detached_worker, monkeypatch, finishes):
    store.init_workspace()
    (store.trio_dir / "roles.toml").write_text("sync_wait_sec = 1\n", encoding="utf-8")
    clock = 0

    def sleep(seconds):
        nonlocal clock
        clock += seconds
        if finishes:
            conv_id, job = next(iter(detached_worker.items()))
            assert worker.run_background_job(store.repo_root, conv_id, job, FakeAdapter(response="Completed")) == 0

    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: clock, sleep=sleep))
    result = mcp_call("trio_ask", task="technical", prompt="Check", repo_path=str(store.repo_root))
    if finishes:
        assert 0 < clock < 1
        assert result["status"] == "done" and result["summary"] == "Completed" and "wait_cmd" not in result
    else:
        assert clock == 1
        assert result["status"] == "running" and "wait_cmd" not in result


def test_status_lists_ten_without_failed_run_log_tails(store):
    now = utc_now_iso()
    for i in range(11):
        store.save_conversation(ConversationRecord(
            conv_id=f"conv_{i}", harness="codex", mode="ask", cwd=str(store.repo_root),
            status="failed", created_at=now, updated_at=now,
        ))
    tail = [f"line {i}" for i in range(25)]
    (store.logs_dir / "ask_conv_10.stderr.log").write_text("\n".join(tail), encoding="utf-8")
    repo_path = str(store.repo_root)
    rows = mcp_call("trio_status", repo_path=repo_path)["conversations"]
    assert [row["conv_id"] for row in rows] == [f"conv_{i}" for i in range(10, 0, -1)]
    assert all(set(row) == {"conv_id", "status", "harness", "mode", "summary"} for row in rows)
    assert "log_tail" not in mcp_call("trio_status", conv_id="conv_10", repo_path=repo_path)
    assert mcp_call("trio_status", conv_id="conv_10", repo_path=repo_path, full=True)["log_tail"].splitlines() == tail[-20:]


def test_running_status_live_log_tail_is_only_in_full_detail(store):
    conv = save_running(store, "wrk_live")
    path = store.logs_dir / f"dispatch_{conv.conv_id}.stdout.log"
    repo = {"repo_path": str(store.repo_root)}
    assert "log_tail" not in mcp_call("trio_status", conv_id=conv.conv_id, full=True, **repo)
    for lines in ([f"live line {i}" for i in range(25)], ["long " + "x" * 400 for _ in range(25)]):
        path.write_text("\n".join(lines), encoding="utf-8", newline="")
        full = mcp_call("trio_status", conv_id=conv.conv_id, full=True, **repo)
        assert full["log_tail"] == "\n".join(lines[-20:])[-4000:]
        compact = mcp_call("trio_status", conv_id=conv.conv_id, **repo)
        assert set(compact) == {"repo", "conv_id", "status"}
        assert all("log_tail" not in row for row in mcp_call("trio_status", **repo)["conversations"])


@pytest.mark.parametrize("interval,finishes", [(1, False), (10, False), (1, True)])
def test_wait_for_conversation_ticks_only_while_in_progress(store, monkeypatch, interval, finishes):
    conv = save_running(store, "wrk_ticks")
    clock = 0
    ticks = []

    def sleep(seconds):
        nonlocal clock
        clock += seconds
        if finishes and clock >= 6:
            conv.status = "done"
            store.save_conversation(conv)

    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: clock, sleep=sleep))
    result = runner.wait_for_conversation(
        store, conv.conv_id, 12, interval=interval,
        on_tick=lambda current, elapsed: ticks.append((current.conv_id, current.status, elapsed)),
    )
    assert ticks == [(conv.conv_id, "running", elapsed) for elapsed in ([5] if finishes else [5, 10])]
    assert result.status == ("done" if finishes else "running")
    assert clock == (6 if finishes else 12)
    ticks.clear()
    runner.wait_for_conversation(store, conv.conv_id, 0, on_tick=lambda *args: ticks.append(args))
    assert not ticks


@pytest.mark.parametrize("case", ["no_ctx", "no_request", "no_meta", "no_token", "token", "zero", "dict", "failure"])
def test_mcp_progress_tick_is_optional_and_safe(store, case, caplog):
    conv = save_running(store, "wrk_progress")
    calls = []

    async def report(*args):
        calls.append(args)
        if case == "failure":
            raise RuntimeError("Host disconnected")

    ctx = SimpleNamespace(report_progress=report)
    if case != "no_request":
        meta = None if case == "no_meta" else SimpleNamespace(progressToken=None if case == "no_token" else 0)
        if case == "dict":
            meta = {"progress_token": "tick"}
        ctx.request_context = SimpleNamespace(meta=meta)
    if case == "no_ctx":
        ctx = None
    with patch.object(mcp_server.from_thread, "run", side_effect=lambda fn, *args: asyncio.run(fn(*args))):
        mcp_server._progress_tick(ctx, 12)(conv, 5.123)
    assert calls == ([(5.1, 12.0, "codex running")] if case in {"token", "zero", "dict", "failure"} else [])
    assert not caplog.records


@pytest.mark.parametrize("requested,expected", [(-1, 0), (2, 2), (110, 110), (300, 300), (600, 300), (999, 300)])
def test_wait_for_conversation_bounds_elapsed_time(store, monkeypatch, requested, expected):
    conv = save_running(store, "wrk_wait")
    intervals = []
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: sum(intervals), sleep=intervals.append))
    status = mcp_call("trio_status", conv_id=conv.conv_id, repo_path=str(store.repo_root), wait_sec=requested)
    assert status["status"] == "running"
    assert intervals == [1] * expected


@pytest.mark.parametrize("change", ["database", "pid_exit", "kernel_exit"])
def test_wait_or_pid_skips_unchanged_database_and_rereads_on_change(store, monkeypatch, change):
    conv = save_running(store, "wrk_wait_cached", pid=os.getpid())
    original_fp = runner._db_fingerprint(store.db_path)
    if change != "database":
        monkeypatch.setattr(runner, "_db_fingerprint", lambda path: original_fp)
    intervals = []
    alive = True
    monkeypatch.setattr(runner, "is_pid_alive", lambda pid: alive)

    def sleep(seconds):
        nonlocal alive
        assert reads.call_count == 1
        intervals.append(seconds)
        if len(intervals) == 250:
            conv.status = "done"
            conv.last_summary = "Finished"
            store.save_conversation(conv)
            alive = change != "pid_exit"

    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: sum(intervals), sleep=sleep))
    wait = runner._wait_for_pid_or_sleep

    def wait_or_pid(pid, seconds):
        wait(pid, seconds)
        return change == "kernel_exit" and len(intervals) == 250

    monkeypatch.setattr(runner, "_wait_for_pid_or_sleep", wait_or_pid)
    with (
        patch.object(store, "get_conversation", wraps=store.get_conversation) as reads,
        patch.object(runner, "refresh_worker_status", wraps=runner.refresh_worker_status) as refresh,
    ):
        result = runner.wait_for_conversation(store, conv.conv_id, 300)
    assert result.status == "done" and result.last_summary == "Finished"
    assert intervals == [1] * 250
    assert reads.call_count == refresh.call_count == 2


def test_wait_or_pid_fingerprint_tracks_database_and_sidecars(tmp_path):
    path = tmp_path / "state.db"
    assert runner._db_fingerprint(path) is None
    path.write_bytes(b"db")
    stat = path.stat()
    assert runner._db_fingerprint(path) == (stat.st_mtime_ns, 2, 0, 0)
    wal, journal = Path(f"{path}-wal"), Path(f"{path}-journal")
    wal.write_bytes(b"wal")
    journal.write_bytes(b"journal")
    assert runner._db_fingerprint(path) == (stat.st_mtime_ns, 2, 3, 7)
    wal.unlink()
    journal.unlink()
    path.write_bytes(b"larger database")
    assert runner._db_fingerprint(path) != (stat.st_mtime_ns, 2, 0, 0)
    path.unlink()
    assert runner._db_fingerprint(path) is None


@pytest.mark.parametrize("pid", [None, -1, 0, os.getpid(), 123456])
def test_wait_or_pid_preserves_monkeypatched_sleep(monkeypatch, pid):
    intervals = []
    monkeypatch.setattr(runner, "time", SimpleNamespace(sleep=intervals.append))
    assert runner._wait_for_pid_or_sleep(pid, 0.25) is False
    assert intervals == [0.25]


@pytest.mark.skipif(os.name != "nt", reason="Windows kernel process waits")
@pytest.mark.parametrize("conversation", [False, True])
def test_wait_or_pid_windows_wakes_on_worker_exit(store, conversation):
    conv = save_running(store, "wrk_wait_native")
    code = "import time; time.sleep(0.2)"
    if conversation:
        code += (
            "; import sqlite3, sys; conn = sqlite3.connect(sys.argv[1]); "
            "conn.execute(\"UPDATE conversations SET status='done'\"); conn.commit(); conn.close()"
        )
    proc = subprocess.Popen([sys.executable, "-c", code, str(store.db_path)], creationflags=CREATE_NO_WINDOW)
    try:
        if conversation:
            conv.pid = proc.pid
            store.save_conversation(conv)
        with patch.object(runner.ctypes, "WinDLL", side_effect=AssertionError("kernel32 reloaded")):
            assert runner.is_pid_alive(os.getpid())
            started = time.monotonic()
            if conversation:
                assert runner.wait_for_conversation(store, conv.conv_id, 10, interval=5).status == "done"
            else:
                assert runner._wait_for_pid_or_sleep(proc.pid, 5) is True
            assert time.monotonic() - started < 1.5
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


def test_claude_read_only_cli_arguments(tmp_path):
    with (
        patch.object(claude, "resolve_cli_command", return_value=(["claude"], "claude")) as resolve,
        patch.object(
            claude, "run_cli_subprocess",
            return_value=ProcessResult(returncode=0, stdout='{"result":"ok"}', stderr="", duration_sec=0),
        ),
    ):
        turn = claude.ClaudeAdapter().run_turn(prompt="Read this", cwd=tmp_path, logs_dir=tmp_path, run_id="test")
    assert turn.ok
    resolve.assert_called_once_with(
        "claude",
        [
            "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
            "--permission-mode", "dontAsk",
            "--tools", "Read,Grep,Glob,WebFetch,WebSearch",
            "--allowedTools", "Read,Grep,Glob,WebFetch,WebSearch,mcp__trio__trio_status",
        ],
    )


def test_claude_workspace_write_allowed_tools(tmp_path):
    with (
        patch.object(claude, "resolve_cli_command", side_effect=lambda name, args: ([name, *args], name)),
        patch.object(
            claude, "run_cli_subprocess",
            return_value=ProcessResult(returncode=0, stdout='{"result":"ok"}', stderr="", duration_sec=0),
        ) as run,
    ):
        turn = claude.ClaudeAdapter().run_turn(
            prompt="Edit this", cwd=tmp_path, sandbox="workspace-write",
            logs_dir=tmp_path, run_id="test",
        )
    assert turn.ok
    argv = run.call_args.kwargs["argv"]
    assert argv[argv.index("--allowedTools") + 1] == "Bash,WebFetch,WebSearch"


def test_claude_dispatch_approves_bash_and_preserves_scoped_reads(store, tmp_path, detached_worker):
    user_roles('[roles.implementation]\nbackend = "claude"')
    directory = tmp_path / "external inputs"
    directory.mkdir()
    store.init_workspace()
    (store.trio_dir / "roles.toml").write_text(
        "[dispatch.claude]\nallow_unsandboxed_write = true\n"
        f"extra_read_dirs = {json.dumps([str(directory)])}\n", encoding="utf-8",
    )
    repo_path = str(store.repo_root)
    reply_ok = ProcessResult(0, '{"type":"result","result":"Completed","session_id":"remote"}', "", 0)
    reply_failed = ProcessResult(1, "", "CLI failure", 0)
    results = iter([reply_ok, reply_failed, reply_ok])
    settings_paths = []
    settings_seen = []

    def run_with_settings(**kwargs):
        argv = kwargs["argv"]
        path = Path(argv[argv.index("--settings") + 1])
        settings_paths.append(path)
        settings_seen.append(json.loads(path.read_text(encoding="utf-8")))
        return next(results)

    with (
        patch.object(claude, "resolve_cli_command", side_effect=lambda name, args: ([name, *args], name)),
        patch.object(claude, "run_cli_subprocess", side_effect=run_with_settings) as run,
    ):
        launched = mcp_call(
            "trio_dispatch", prompt="Read these inputs and edit the project", repo_path=repo_path,
        )
        conv_id = launched["conv_id"]
        assert worker.run_background_job(store.repo_root, conv_id, detached_worker[conv_id]) == 0
        status = mcp_call("trio_status", conv_id=conv_id, repo_path=repo_path, full=True)
        assert store.get_conversation(conv_id).extra_read_dirs == [str(directory)]

        failed = mcp_call("trio_reply", conv_id=conv_id, message="Continue", repo_path=repo_path)
        assert failed["status"] == "running"
        assert worker.run_background_job(store.repo_root, conv_id, detached_worker[conv_id]) == 1
        retried = mcp_call("trio_reply", conv_id=conv_id, repo_path=repo_path)
        retry_id = retried["conv_id"]
        assert worker.run_background_job(store.repo_root, retry_id, detached_worker[retry_id]) == 0
        assert store.get_conversation(retry_id).retry_of == conv_id

    suffix = directory.as_posix().split(":", 1)[-1]
    prefix = f"//{directory.drive[0].lower()}" if directory.drive else "/"
    path_rule = prefix + suffix
    for call, settings in zip(run.call_args_list, settings_seen, strict=True):
        argv = call.kwargs["argv"]
        assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
        assert argv[argv.index("--allowedTools") + 1] == "Bash,WebFetch,WebSearch"
        assert "--add-dir" not in argv
        assert "--tools" not in argv
        assert "--dangerously-skip-permissions" not in argv
        assert settings == {"permissions": {
            "allow": [f"Read({path_rule})", f"Read({path_rule}/**)"],
            "deny": [f"Edit({path_rule})", f"Edit({path_rule}/**)"],
        }}
        assert f"read-only input, including when using Bash:\n{directory}" in call.kwargs["stdin_text"]
    assert len(settings_paths) == 3 and not any(path.exists() for path in settings_paths)


@pytest.mark.skipif(os.name != "nt", reason="requires a real Windows command processor")
@pytest.mark.parametrize("suffix", [".cmd", ".bat"])
def test_claude_settings_survive_a_real_windows_batch_launcher(tmp_path, monkeypatch, suffix):
    launcher_dir = tmp_path / "Bash bridge &(tools)"
    settings_dir = tmp_path / "temp &(input)"
    inputs = tmp_path / "reports &(source)"
    for directory in (launcher_dir, settings_dir, inputs):
        directory.mkdir()
    script = launcher_dir / "inspect_settings.py"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "path = Path(sys.argv[sys.argv.index('--settings') + 1])\n"
        "payload = [str(path), json.loads(path.read_text(encoding='utf-8')), sys.stdin.read()]\n"
        "print(json.dumps({'type': 'result', 'result': json.dumps(payload)}))\n",
        encoding="utf-8",
    )
    (launcher_dir / f"claude{suffix}").write_text(
        '@"%TRIO_TEST_BATCH_PYTHON%" "%~dp0inspect_settings.py" %*\n', encoding="utf-8",
    )
    monkeypatch.setenv("PATH", str(launcher_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("TRIO_TEST_BATCH_PYTHON", sys.executable)
    turn = claude.ClaudeAdapter().run_turn(
        prompt="Read A & B.", cwd=tmp_path, sandbox="workspace-write",
        extra_read_dirs=[str(inputs)], extra_env={"TMP": str(settings_dir)}, logs_dir=tmp_path,
        run_id="batch-settings",
    )
    assert turn.ok, turn.raw_error
    path, settings, prompt = json.loads(turn.response_text)
    assert Path(path).parent == settings_dir and not Path(path).exists()
    assert prompt == "Read A & B."
    pattern = f"//{inputs.drive[0].lower()}{inputs.as_posix()[2:]}"
    assert settings == {"permissions": {
        "allow": [f"Read({pattern})", f"Read({pattern}/**)"],
        "deny": [f"Edit({pattern})", f"Edit({pattern}/**)"],
    }}


@pytest.mark.parametrize("case", ["relative", "missing", "overlap", "other_harness"])
def test_dispatch_rejects_unusable_extra_read_dirs(store, tmp_path, case):
    backend = "agy" if case == "other_harness" else "claude"
    user_roles(f'[roles.implementation]\nbackend = "{backend}"')
    directory = tmp_path / "inputs"
    directory.mkdir()
    paths = {
        "relative": "relative/dir", "missing": str(tmp_path / "missing"), "overlap": str(store.repo_root),
    }
    store.init_workspace()
    (store.trio_dir / "roles.toml").write_text(
        "[dispatch]\n"
        + f"extra_read_dirs = {json.dumps([paths.get(case, str(directory))])}\n", encoding="utf-8",
    )
    out = mcp_call(
        "trio_dispatch", prompt="Test", repo_path=str(store.repo_root), worktree=False,
    )
    assert out["error_code"] == "invalid_argument"
    assert store.list_conversations() == []


@pytest.mark.skipif(os.name != "nt", reason="Windows subprocess creation flag")
def test_cli_and_git_subprocesses_use_create_no_window(tmp_path):
    with patch.object(subprocess, "Popen") as popen:
        popen.return_value.wait.return_value = 0
        run_cli_subprocess(argv=[sys.executable, "-c", "pass"], cwd=tmp_path)
    assert popen.call_args.kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW

    completed = subprocess.CompletedProcess(["git", "--version"], 0, b"git\n", b"")
    with patch.object(subprocess, "run", return_value=completed) as run:
        workspace.git_run(tmp_path, "--version")
    assert run.call_args.kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW


def test_process_timeout_and_missing_cwd(tmp_path):
    missing = run_cli_subprocess(argv=[sys.executable, "-c", "pass"], cwd=tmp_path / "nope", timeout_sec=5)
    assert missing.returncode == -1
    assert not missing.timed_out
    assert "does not exist" in missing.stderr

    timed_out = run_cli_subprocess(
        argv=[sys.executable, "-c", "import time; print('partial output', flush=True); time.sleep(10)"],
        cwd=tmp_path,
        timeout_sec=1,
        logs_dir=tmp_path / "logs", run_id="timeout",
    )
    assert timed_out.returncode == -1
    assert timed_out.timed_out and timed_out.stdout.strip() == "partial output"
    assert "timed out" in timed_out.stderr.lower()
    assert timed_out.stderr_log.read_bytes().decode("utf-8") == timed_out.stderr
    assert timed_out.stdout_log.read_bytes().decode("utf-8") == timed_out.stdout


def test_mcp_server_tool_schema_and_structured_errors(store, inline_worker):
    tools = asyncio.run(mcp.list_tools())
    expected = {
        "trio_ask": {"task", "prompt", "targets", "to", "repo_path"},
        "trio_dispatch": {"prompt", "worktree", "accept_cmd", "design_doc", "to", "repo_path"},
        "trio_reply": {"conv_id", "message", "repo_path"},
        "trio_status": {"conv_id", "wait_sec", "full", "response_only", "repo_path"},
        "trio_apply": {"conv_id", "include_ignored", "repo_path"},
    }
    assert len(tools) == 5
    assert {t.name: set(t.input_schema["properties"]) for t in tools} == expected
    schemas = [{"name": t.name, "description": t.description, "inputSchema": t.input_schema} for t in tools]
    assert sum(len(t.input_schema["properties"]) for t in tools) == 22
    assert len(json.dumps(schemas)) < 3600
    assert all(t.input_schema["additionalProperties"] is False for t in tools)
    ask = next(t.input_schema for t in tools if t.name == "trio_ask")
    assert ask["required"] == ["prompt"] and ask["properties"]["task"]["default"] == "technical"
    assert ask["properties"]["task"]["enum"] == ["design", "technical", "review", "second_opinion"]
    assert all(t.input_schema["properties"]["repo_path"]["default"] == "." for t in tools)

    repo_path = str(store.repo_root)
    err = mcp_call("trio_status", conv_id="conv_does_not_exist", repo_path=repo_path)
    assert err["status"] == "failed" and err["error_code"] == "not_found" and err["repo"] == repo_path

    with patch("trio_mcp.runner.get_adapter", return_value=FakeAdapter(response="MCP_OK")):
        asked = mcp_call("trio_ask", prompt="hi", repo_path=repo_path)
    assert asked["status"] == "done" and asked["summary"] == "MCP_OK" and asked["repo"] == repo_path

    listed = mcp_call("trio_status", repo_path=repo_path)
    assert listed["repo"] == repo_path
    assert list(listed["roles"]) == list(config.ROLE_MODES)
    assert all(isinstance(cfg["available"], bool) for cfg in listed["roles"].values())
    assert listed["roles"]["design"]["model"] == "claude-opus-5-5-high"
    assert len(listed["conversations"]) == 1
    assert "last_response" not in listed["conversations"][0]
    detail = mcp_call("trio_status", conv_id=asked["conv_id"], repo_path=repo_path, full=True)
    assert detail["last_response"] == "MCP_OK" and detail["repo"] == repo_path


@pytest.mark.parametrize("tool,arguments", [
    ("trio_ask", {"task": "technical"}),
    ("trio_ask", {"prompt": "bad", "to": "agy"}),
    ("trio_ask", {"task": "implementation", "prompt": "bad"}),
    ("trio_dispatch", {"prompt": "bad", "to": "agy"}),
    ("trio_reply", {"conv_id": "x", "model": "other"}),
    ("trio_status", {"verbose": True}),
    ("trio_apply", {"conv_id": "x", "force": True}),
])
def test_mcp_rejects_invalid_calls_before_execution(store, tool, arguments):
    args = {**arguments, "repo_path": str(store.repo_root)}
    with pytest.raises(ToolError, match="validation error"):
        asyncio.run(mcp.call_tool(tool, args))

    async def call():
        async with connected_mcp_client() as client:
            return await client.call_tool(tool, args)

    assert asyncio.run(call()).is_error
    assert not store.db_path.exists()


def test_mcp_honors_user_opt_out_for_second_opinion(store, inline_worker, monkeypatch):
    monkeypatch.chdir(store.repo_root)
    adapter = FakeAdapter("agy")
    user_roles("[roles.second_opinion]\nenabled = false\n")
    with patch.object(runner, "get_adapter", return_value=adapter):
        denied = mcp_call("trio_ask", task="second_opinion", prompt="Check")
        assert denied["error_code"] == "invalid_argument" and denied["repo"] == str(store.repo_root)
        assert "enabled" in denied["error"] and not store.db_path.exists()
        user_roles("[roles.second_opinion]\nenabled = true\n")
        result = mcp_call("trio_ask", task="second_opinion", prompt="Check")
    assert result == {"conv_id": result["conv_id"], "status": "done", "summary": adapter.response}
    saved = store.get_conversation(result["conv_id"])
    assert (saved.role, saved.harness, saved.model) == ("second_opinion", "agy", "gemini-4-neon-high")


def test_design_ask_uses_bounded_host_files_and_warns_about_denied_actions(store, inline_worker):
    repo = store.repo_root
    (repo / "long.md").write_text("start" + "a" * 70_000 + "hidden tail", encoding="utf-8")

    def run(**kwargs):
        argv, cwd = kwargs["argv"], kwargs["cwd"]
        assert "--add-dir" not in argv and "--sandbox" in argv and cwd.parent == store.scratch_ctx_dir
        spill = Path(argv[1].split('"')[1])
        assert spill.parent == cwd
        prompt = spill.read_text(encoding="utf-8")
        assert prompt.startswith("Plan\n\nRepository files supplied by the host:")
        context = prompt.split("Repository files supplied by the host:\n")[1].split("\n\nFor web research")[0]
        assert "baseline" in context and "start" in context and "hidden tail" not in context
        assert len(context) == 64_000 and "[TRUNCATED" in context
        payload = {"status": "SUCCESS", "response": "A plan", "denied_actions": [{"action": "read_file"}] * 2}
        return ProcessResult(0, json.dumps({"event": "result", "result": payload}), "", 0)

    with patch.object(agy, "find_agy_binary", return_value="agy"), patch.object(agy, "run_cli_subprocess", side_effect=run):
        result = mcp_call("trio_ask", task="design", prompt="Plan", targets=["tracked.txt", "long.md"], repo_path=str(repo))
    assert result["status"] == "done" and result["warnings"] == ["agy denied_actions: read_file"]
    assert store.get_conversation(result["conv_id"]).warnings == result["warnings"]
    for path in ("../unrelated", "missing.txt"):
        rejected = mcp_call("trio_ask", task="design", prompt="Plan", targets=path, repo_path=str(repo))
        assert rejected["error_code"] == "invalid_argument"


def test_detached_role_route_survives_reply_retry_and_settings_changes(store, detached_worker):
    user_roles('[ask.agy]\neffort = "medium"\n')
    adapter = FakeAdapter("agy")
    args = {"repo_path": str(store.repo_root)}
    first = mcp_call("trio_ask", task="design", prompt="Plan", targets="tracked.txt", **args)
    conv_id = first["conv_id"]
    assert json.loads(detached_worker[conv_id].read_text(encoding="utf-8"))["role"] == "design"
    assert worker.run_background_job(store.repo_root, conv_id, detached_worker[conv_id], adapter) == 0
    user_roles('[roles.design]\nbackend = "claude"\nmodel = "other"\n[ask.agy]\neffort = "high"\n')
    mcp_call("trio_reply", conv_id=conv_id, message="Refine", **args)
    adapter.response = ""
    assert worker.run_background_job(store.repo_root, conv_id, detached_worker[conv_id], adapter) == 1
    retry = mcp_call("trio_reply", conv_id=conv_id, **args)["conv_id"]
    adapter.response = "New plan"
    assert worker.run_background_job(store.repo_root, retry, detached_worker[retry], adapter) == 0
    for key in (conv_id, retry):
        conv = store.get_conversation(key)
        assert (conv.role, conv.harness, conv.model, conv.effort) == ("design", "agy", "claude-opus-5-5-high", None)
    assert [call["session_id"] for call in adapter.calls] == [None, "agy-session", None]
    first, follow_up, replay = adapter.calls
    assert all(call["effort"] is None for call in adapter.calls)
    assert first["prompt"] == replay["prompt"] and "baseline" in replay["prompt"]
    assert follow_up["prompt"] == "Refine"


def test_mcp_dispatch_design_doc_requires_opt_in_and_safe_worktree(store):
    args = {"repo_path": str(store.repo_root), "prompt": "Design"}
    disabled = mcp_call("trio_dispatch", design_doc="plan.md", **args)
    assert "allow_design_doc" in disabled["error"]
    user_roles("[roles.design]\nallow_design_doc = true")
    for path in ("", "../plan.md", ".git/config", "nested/.TrIo/config", str(store.repo_root / "plan.md")):
        assert mcp_call("trio_dispatch", design_doc=path, **args)["error_code"] == "invalid_argument"
    result = mcp_call("trio_dispatch", design_doc="plan.md", worktree=False, **args)
    assert "worktree" in result["error"] and not store.db_path.exists()


@pytest.mark.parametrize("backend", ["agy", "claude"])
def test_design_doc_is_host_written_before_diff_and_acceptance(store, inline_worker, backend):
    user_roles(f'[roles.design]\nbackend = "{backend}"\nallow_design_doc = true\n'
               f'[dispatch.{backend}]\nallow_unsandboxed_write = false\n')
    relative = "docs/plan.md"
    adapter = FakeAdapter(backend, "# Plan\n\nBuild the index.\n")
    repo = {"repo_path": str(store.repo_root)}
    check = [sys.executable, "-c", "from pathlib import Path; assert Path('docs/plan.md').is_file()"]
    with patch.object(runner, "get_adapter", return_value=adapter):
        out = mcp_call("trio_dispatch", design_doc=relative, prompt="Plan", accept_cmd=check, **repo)
        conv = store.get_conversation(out["conv_id"])
        assert conv.role == "design" and conv.design_doc == relative and conv.harness == backend
        assert conv.acceptance.exit_code == 0 and conv.diff_status == "changed"
        assert out["changed_paths"] == [relative] and out["next"] == "trio_apply" and "diff_stat" not in out
        assert "Build the index" in conv.diff_excerpt and not (store.repo_root / relative).exists()
        doc = Path(conv.worktree_path) / relative
        assert doc.read_bytes() == adapter.response.encode()
        adapter.response = "# Revised plan\n"
        reply = mcp_call("trio_reply", conv_id=conv.conv_id, message="Revise", **repo)
        assert reply["status"] == "done" and doc.read_bytes() == adapter.response.encode()
        assert all(call["sandbox"] == "read-only" for call in adapter.calls)
        assert all("complete document" in call["prompt"] for call in adapter.calls)
    assert mcp_call("trio_apply", conv_id=conv.conv_id, **repo)["status"] == "done"
    assert (store.repo_root / relative).read_text(encoding="utf-8") == adapter.response


def test_design_doc_empty_output_does_not_replace_file_and_retry_stays_read_only(store):
    user_roles("[roles.design]\nallow_design_doc = true")
    adapter = FakeAdapter("agy", response=" ")
    conv = relay.dispatch_peer(store, prompt="Draft", design_doc="tracked.txt", adapter_override=adapter).conversation
    doc = Path(conv.worktree_path) / "tracked.txt"
    assert conv.error_code == "empty_response" and doc.read_text(encoding="utf-8") == "baseline\n"
    adapter.response = "Replacement"
    retry = relay.retry_peer(store, conv_id=conv.conv_id, background=False, adapter_override=adapter).conversation
    assert retry.design_doc == "tracked.txt" and adapter.calls[-1]["sandbox"] == "read-only"
    assert doc.read_text(encoding="utf-8") == "Replacement"


def test_mcp_running_receipts_for_ask_dispatch_and_reply(store, detached_worker):
    repo = {"repo_path": str(store.repo_root)}
    asked = mcp_call("trio_ask", task="technical", prompt="Check", **repo)
    dispatched = mcp_call("trio_dispatch", prompt="Edit", worktree=False, **repo)
    assert worker.run_background_job(
        store.repo_root, asked["conv_id"], detached_worker[asked["conv_id"]], FakeAdapter(),
    ) == 0
    replied = mcp_call("trio_reply", conv_id=asked["conv_id"], message="Continue", **repo)
    for result in (asked, dispatched, replied):
        assert result["status"] == "running"
        assert set(result) == {"repo", "conv_id", "status"}

    conv = store.get_conversation(dispatched["conv_id"])
    conv.last_summary = "Progress " * 50
    store.save_conversation(conv)
    listed = mcp_call("trio_status", **repo)["conversations"]
    row = next(row for row in listed if row["conv_id"] == conv.conv_id)
    assert row["summary"] == conv.last_summary[:200] and "wait_cmd" not in row
    full = mcp_call("trio_status", conv_id=conv.conv_id, full=True, **repo)
    assert full["summary"].startswith("Still running") and full["cancel_cmd"] and "--compact" in full["wait_cmd"]


@asynccontextmanager
async def connected_mcp_client(list_roots_callback=None):
    server = mcp._lowlevel_server
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with asyncio.TaskGroup() as tasks:
            serving = tasks.create_task(server.run(*server_streams, server.create_initialization_options()))
            try:
                async with ClientSession(*client_streams, list_roots_callback=list_roots_callback) as client:
                    await client.initialize()
                    yield client
            finally:
                serving.cancel()


@pytest.mark.parametrize("name", ["trio_ask", "trio_dispatch", "trio_reply", "trio_status"])
@pytest.mark.parametrize("with_token", [False, True])
def test_mcp_forwards_context_and_progress_without_changing_compact_results(store, monkeypatch, name, with_token):
    conv = save_running(store, "wrk_notify")
    notifications = []
    monkeypatch.setattr(mcp_server, "sync_wait_seconds", lambda settings: 12)
    monkeypatch.setattr(mcp_server, "dispatch_wait_seconds", lambda settings: 12)
    for entry in ("ask_peer", "dispatch_peer", "reply_peer"):
        monkeypatch.setattr(mcp_server, entry, lambda *args, **kwargs: relay.RelayOutcome(conversation=conv))

    def waiting(_store, conv_id, wait_sec, *, interval=1, on_tick, response_only=False):
        assert conv_id == conv.conv_id and wait_sec == 12
        on_tick(conv, 5.123)
        return conv

    monkeypatch.setattr(mcp_server, "wait_for_conversation", waiting)

    async def progress(progress, total, message):
        notifications.append((progress, total, message))

    arguments = {"repo_path": str(store.repo_root)}
    if name in {"trio_ask", "trio_dispatch"}:
        arguments["prompt"] = "Check progress"
        if name == "trio_ask":
            arguments["task"] = "technical"
    else:
        arguments["conv_id"] = conv.conv_id
        arguments["message" if name == "trio_reply" else "wait_sec"] = "Continue" if name == "trio_reply" else 12

    async def call():
        async with connected_mcp_client() as client:
            return await client.call_tool(name, arguments, progress_callback=progress if with_token else None)

    response = asyncio.run(call())
    assert not response.is_error
    result = json.loads(response.content[0].text)
    assert set(result) == {"repo", "conv_id", "status"}
    assert notifications == ([(5.1, 12.0, "codex running")] if with_token else [])


@pytest.mark.parametrize("case", ["git", "directory", "missing", "file", "host", "explicit"])
@pytest.mark.filterwarnings("ignore:The roots capability is deprecated:mcp.shared.exceptions.MCPDeprecationWarning")
def test_mcp_default_repo_fallback(store, tmp_path, monkeypatch, case):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    git_environment = workspace.git_environment
    monkeypatch.setattr(workspace, "git_environment", lambda *args, **kwargs: dict(
        git_environment(*args, **kwargs), GIT_CEILING_DIRECTORIES=str(tmp_path),
    ))
    nested = store.repo_root / "nested"
    nested.mkdir()
    directory = tmp_path / "default"
    directory.mkdir()
    non_directory = tmp_path / "file"
    non_directory.write_text("not a directory")
    fallback = {"git": nested, "missing": tmp_path / "missing", "file": non_directory}.get(case, directory)
    monkeypatch.setenv("TRIO_DEFAULT_REPO", str(fallback))
    for path, conv_id in ((cwd, "cwd"), (store.repo_root, "git"), (directory, "directory")):
        save_running(TrioStore(path), conv_id)

    async def roots(_context):
        return ListRootsResult(roots=[Root(uri=store.repo_root.as_uri())])

    arguments = {"repo_path": str(store.repo_root) if case == "explicit" else "."}

    async def call():
        async with connected_mcp_client(roots if case == "host" else None) as client:
            return await client.call_tool("trio_status", arguments)

    response = asyncio.run(call())
    assert not response.is_error
    result = json.loads(response.content[0].text)
    if case in {"missing", "file"}:
        assert result["error_code"] == "invalid_argument" and "TRIO_DEFAULT_REPO" in result["error"]
        return
    expected = store.repo_root if case in {"git", "host", "explicit"} else directory if case == "directory" else cwd
    assert result.get("repo") == (str(expected) if case == "explicit" else None)
    assert [row["conv_id"] for row in result["conversations"]] == [
        "git" if expected == store.repo_root else "directory" if expected == directory else "cwd"
    ]


@pytest.mark.parametrize("case", ["omitted", "dot", "unsupported", "error", "timeout", "non_git", "explicit", "multi"])
@pytest.mark.filterwarnings("ignore:The roots capability is deprecated:mcp.shared.exceptions.MCPDeprecationWarning")
def test_mcp_workspace_repo(store, tmp_path, monkeypatch, case):
    cwd = store.repo_root
    monkeypatch.chdir(cwd)
    # Test temp directories can sit under the checkout that launched pytest.
    git_environment = workspace.git_environment

    def fixture_git_environment(*args, **kwargs):
        return dict(git_environment(*args, **kwargs), GIT_CEILING_DIRECTORIES=str(tmp_path))

    monkeypatch.setattr(workspace, "git_environment", fixture_git_environment)
    workspace_repo = tmp_path / "workspace repo"
    workspace_repo.mkdir()
    git(workspace_repo, "init")
    workspace_subdir = workspace_repo / "nested folder"
    workspace_subdir.mkdir()
    non_git = tmp_path / "non-git"
    non_git.mkdir()
    explicit = cwd / "explicit"
    explicit.mkdir()

    save_running(store, "cwd", os.getpid())
    save_running(TrioStore(workspace_repo), "workspace", os.getpid())
    if case == "explicit":
        save_running(TrioStore(explicit), "explicit", os.getpid())

    roots_calls = 0

    async def list_roots(_context):
        nonlocal roots_calls
        roots_calls += 1
        if case == "timeout":
            await asyncio.Event().wait()
        if case == "error":
            return ErrorData(code=METHOD_NOT_FOUND, message="Cannot list roots")
        paths = [non_git] if case == "non_git" else [non_git, workspace_subdir, workspace_repo]
        if case == "multi":
            paths.append(cwd)
        return ListRootsResult(roots=[Root(uri=path.as_uri()) for path in paths])

    if case == "timeout":
        monkeypatch.setattr(mcp_server, "ROOTS_TIMEOUT_SEC", 0.1)
    args = {"dot": {"repo_path": "."}, "explicit": {"repo_path": "explicit"}}.get(case, {})

    async def call():
        async with connected_mcp_client(None if case == "unsupported" else list_roots) as client:
            return await client.call_tool("trio_status", args)

    response = asyncio.run(asyncio.wait_for(call(), timeout=10))
    assert not response.is_error
    result = json.loads(response.content[0].text)
    if case == "multi":
        assert result["error_code"] == "invalid_argument"
        assert all(str(repo) in result["error"] for repo in (workspace_repo, cwd))
        assert "repo_path explicitly" in result["error"]
        return
    expected_id = {"omitted": "workspace", "dot": "workspace", "explicit": "explicit"}.get(case, "cwd")
    assert result.get("repo") == (str(cwd) if case == "explicit" else None)
    assert [row["conv_id"] for row in result["conversations"]] == (["explicit", "cwd"] if case == "explicit" else [expected_id])
    assert roots_calls == (0 if case in {"unsupported", "explicit"} else 1)


@pytest.mark.filterwarnings("ignore:The roots capability is deprecated:mcp.shared.exceptions.MCPDeprecationWarning")
def test_mcp_explicit_waits_overlap(store, monkeypatch):
    user_roles("sync_wait_sec = 50\n")
    repo_path = str(store.repo_root)
    running = {name: save_running(store, name, os.getpid()) for name in ("one", "two")}
    both_waiting = Barrier(2, timeout=5)

    def ask(_store, *, prompt, **_kwargs):
        return relay.RelayOutcome(conversation=running[prompt])

    def slow_wait(_store, conv_id, wait_sec, *, interval, on_tick):
        assert wait_sec == 50
        both_waiting.wait()
        return running[conv_id].model_copy(update={"status": "done", "last_response": "Finished"})

    monkeypatch.setattr(mcp_server, "ask_peer", ask)
    monkeypatch.setattr(mcp_server, "wait_for_conversation", slow_wait)

    async def list_roots(_context):
        return ListRootsResult(roots=[Root(uri=store.repo_root.as_uri())])

    async def call_both():
        async with connected_mcp_client(list_roots) as client:
            return await asyncio.gather(*(client.call_tool("trio_ask", {"task": "technical", "prompt": name}) for name in running))

    for name, response in zip(running, asyncio.run(call_both()), strict=True):
        assert not response.is_error
        result = json.loads(response.content[0].text)
        assert result == {"conv_id": name, "status": "done", "summary": "Finished"}


@pytest.mark.parametrize("review,final,verdict", [
    ([], "REVISE\nConcrete issue.", "REVISE"),
    ("tracked.txt", "Findings\nPASS later.", "UNKNOWN"),
])
def test_review_uses_only_final_codex_message(store, inline_worker, review, final, verdict):
    (store.repo_root / "tracked.txt").write_text("edited\n", encoding="utf-8")
    stdout = "\n".join(
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": message}})
        for message in ["PASS: I'll compare the changes.", final]
    )
    with (
        patch.object(codex, "resolve_cli_command", return_value=(["codex"], "codex")),
        patch.object(codex, "run_cli_subprocess", return_value=ProcessResult(0, stdout, "", 0)) as run,
    ):
        result = mcp_call("trio_ask", task="review", prompt="Review", targets=review, repo_path=str(store.repo_root))
    assert (result["verdict"], result["summary"]) == (verdict, final)
    assert run.call_args.kwargs["stdin_text"].endswith(
        "Line 1 of your FINAL message MUST be exactly PASS or REVISE."
    )
    saved = store.get_conversation(result["conv_id"])
    assert saved.verdict == verdict
    assert store.response_path(saved.conv_id).read_text(encoding="utf-8") == final


@pytest.mark.parametrize("peer,harness", [("claude", "claude"), ("gemini", "agy"), ("agy-claude", "agy")])
def test_peer_review_retains_read_only_route_across_follow_up_and_retry(store, detached_worker, peer, harness):
    repo = {"repo_path": str(store.repo_root)}
    adapter = FakeAdapter(harness, response="REVISE\nMissing a case.")

    def finish(result, expected=0):
        cid = result["conv_id"]
        assert worker.run_background_job(store.repo_root, cid, detached_worker[cid], adapter) == expected
        saved = store.get_conversation(cid)
        assert (saved.mode, saved.peer, saved.harness) == ("review", peer, harness)
        if harness == "agy":
            assert Path(saved.cwd) == store.scratch_ctx_dir / cid
        return saved

    initial = finish(mcp_call("trio_ask", task="review", prompt="Check", targets="tracked.txt", to=peer, **repo))
    assert initial.verdict == "REVISE" and "baseline" in adapter.calls[0]["prompt"]
    assert mcp_call("trio_status", conv_id=initial.conv_id, full=True, **repo)["peer"] == peer
    adapter.response = ""
    failed = finish(mcp_call("trio_reply", conv_id=initial.conv_id, message="Recheck", **repo), expected=1)
    assert failed.verdict == "UNKNOWN"
    adapter.response = "PASS"
    retried = finish(mcp_call("trio_reply", conv_id=failed.conv_id, **repo))
    assert retried.retry_of == initial.conv_id and retried.verdict == "PASS"
    assert [call["session_id"] for call in adapter.calls] == [None, f"{harness}-session", None]
    assert all(call["sandbox"] == "read-only" and call["model"] == initial.model for call in adapter.calls)
    assert all(call["prompt"].endswith(review.REVIEW_INSTRUCTION) for call in adapter.calls)


def test_gemini_opt_out_applies_to_each_operation_and_existing_reviews(store, detached_worker):
    repo = {"repo_path": str(store.repo_root)}
    user_roles("[roles.second_opinion]\nenabled = false\n")
    for name, args in (("trio_ask", {}), ("trio_ask", {"task": "review"}), ("trio_dispatch", {})):
        result = mcp_call(name, to="gemini", prompt="Check", **args, **repo)
        assert result["error_code"] == "invalid_argument" and "enabled" in result["error"]
    assert not detached_worker
    user_roles("[roles.second_opinion]\nenabled = true\n")
    review_job = mcp_call("trio_ask", task="review", prompt="Check", targets="tracked.txt", to="gemini", **repo)
    cid = review_job["conv_id"]
    assert worker.run_background_job(store.repo_root, cid, detached_worker[cid], FakeAdapter("agy", "PASS")) == 0
    user_roles("[roles.second_opinion]\nenabled = false\n")
    assert "resumable" not in mcp_call("trio_status", conv_id=cid, full=True, **repo)
    assert mcp_call("trio_reply", conv_id=cid, message="More", **repo)["error_code"] == "invalid_argument"
    assert store.get_conversation(cid).status == "done"


def test_named_peer_keeps_its_model_family_and_respects_operation_policy(store):
    settings = {"review": {"agy": {"model": "gemini-custom-high", "timeout_sec": 222, "effort": "low"}},
                "roles": {"second_opinion": {"timeout_sec": 333}}}
    gemini = config.resolve_route(settings, "review", peer="gemini")
    claude = config.resolve_route(settings, "review", peer="agy-claude")
    assert (gemini.model, gemini.timeout_sec, gemini.effort) == ("gemini-custom-high", 333, None)
    assert (claude.model, claude.timeout_sec, claude.effort) == ("claude-opus-5-5-high", 222, None)
    with pytest.raises(ValueError, match="gemini"):
        relay.ask_peer(store, peer="gemini", model="claude-other", prompt="Check", adapter_override=FakeAdapter())
    user_roles("[roles.review]\nenabled = false\n")
    with pytest.raises(ValueError, match="disabled"):
        relay.review_diff(store, to="codex", adapter_override=FakeAdapter())
    assert not store.db_path.exists()


def test_unknown_review_and_empty_diff_have_unknown_verdict(store):
    empty = relay.review_diff(store, adapter_override=FakeAdapter())
    assert empty.verdict == "UNKNOWN"
    (store.repo_root / "tracked.txt").write_text("edited\n", encoding="utf-8")
    unknown = relay.review_diff(store, adapter_override=FakeAdapter(response="Cannot verify."))
    assert unknown.verdict == "UNKNOWN"


def test_mode_timeouts_on_normal_entry_points(store):
    adapter = FakeAdapter()
    (store.repo_root / "tracked.txt").write_text("edited\n", encoding="utf-8")
    relay.ask_peer(store, prompt="Strategize", to="agy", adapter_override=adapter)
    relay.ask_peer(store, prompt="Design", to="claude", adapter_override=adapter)
    relay.dispatch_peer(store, prompt="Build", use_worktree=False, adapter_override=adapter)
    relay.review_diff(store, adapter_override=adapter)
    assert [call["timeout_sec"] for call in adapter.calls] == [600, 1800, 1800, 1800]
    (store.trio_dir / "roles.toml").write_text("[review.codex]\ntimeout_sec = 72\n", encoding="utf-8")
    relay.review_diff(store, adapter_override=adapter)
    assert adapter.calls[-1]["timeout_sec"] == 72
    relay.review_diff(store, timeout_sec=95, adapter_override=adapter)
    assert adapter.calls[-1]["timeout_sec"] == 95


@pytest.mark.parametrize(
    "module,adapter_type,events,expected",
    [
        (codex, codex.CodexAdapter, [
            {"type": "thread.started", "thread_id": "remote"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "First"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Second"}},
        ], "First\n\nSecond"),
        (claude, claude.ClaudeAdapter, [
            {"type": "system", "session_id": "remote"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "First"}]}},
            {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "Second"}}},
        ], "First\n\nSecond"),
        (agy, agy.AgyAdapter, [
            {"event": "init", "conversation_id": "remote"},
            {"event": "step_update", "step_update": {"step_index": 1, "step_type": "agent_response", "text_delta": "First"}},
            {"event": "step_update", "step_update": {"step_index": 2, "step_type": "tool", "text_delta": "Ignore"}},
            {"event": "step_update", "step_update": {"step_index": 3, "step_type": "agent_response", "text_delta": "Sec"}},
            {"event": "step_update", "step_update": {"step_index": 3, "step_type": "agent_response", "text_delta": "ond"}},
        ], "First\n\nSecond"),
    ],
)
def test_timeout_persists_emitted_agent_output(store, module, adapter_type, events, expected):
    stdout = "\n".join(json.dumps(event) for event in events) + '\n{"unfinished"'
    binary = "find_agy_binary" if module is agy else "resolve_cli_command"
    with (
        patch.object(module, binary, return_value="agy" if module is agy else (["cli"], "cli")),
        patch.object(module, "run_cli_subprocess", return_value=ProcessResult(-1, stdout, "", 1, timed_out=True)),
    ):
        out = relay.ask_peer(store, prompt="Original", to=adapter_type.name, timeout_sec=1, adapter_override=adapter_type())
    conv = store.get_conversation(out.conversation.conv_id)
    assert (conv.status, conv.last_response, conv.remote_session_id, conv.resumable) == ("timeout", expected, "remote", True)
    assert store.response_path(conv.conv_id).read_text(encoding="utf-8") == expected


@pytest.mark.parametrize("mode,background", [("ask", False), ("dispatch", True), ("review", False)])
def test_retry_replays_original_prompt_with_a_fresh_session(store, detached_worker, mode, background):
    failed_adapter = FakeAdapter()
    with patch.object(failed_adapter, "run_turn", return_value=TurnResult(
        adapter_name="codex", ok=False, timed_out=mode == "ask", raw_error="Original failure", session_id="old",
    )):
        if mode == "ask":
            first = relay.ask_peer(store, prompt="First prompt", to="claude", adapter_override=failed_adapter)
        elif mode == "dispatch":
            first = relay.dispatch_peer(store, prompt="First prompt", adapter_override=failed_adapter)
        else:
            (store.repo_root / "tracked.txt").write_text("edited\n", encoding="utf-8")
            first = relay.review_diff(store, focus="First prompt", adapter_override=failed_adapter)

    original = first.conversation
    adapter = FakeAdapter(response="REVISE\nNew finding")
    with patch("trio_mcp.runner.get_adapter", return_value=adapter):
        retry = mcp_call(
            "trio_reply", conv_id=original.conv_id, repo_path=str(store.repo_root),
        )
    assert retry["conv_id"] != original.conv_id
    assert retry["status"] == "running"
    if background:
        with pytest.raises(RuntimeError, match="still running in this worktree"):
            relay.cleanup_worktree(store, original.conv_id)
    job = detached_worker[retry["conv_id"]]
    assert worker.run_background_job(store.repo_root, retry["conv_id"], job, adapter_override=adapter) == 0
    call = adapter.calls[0]
    assert call["session_id"] is None and str(call["cwd"]) == original.cwd
    assert call["timeout_sec"] == original.timeout_sec
    assert "First prompt" in call["prompt"]
    assert call["sandbox"] == ("workspace-write" if mode == "dispatch" else "read-only")
    done = store.get_conversation(retry["conv_id"])
    assert done.status == "done" and done.retry_of == original.conv_id
    if mode == "review":
        assert done.verdict == "REVISE"
    assert store.get_conversation(original.conv_id).error == "Original failure"
    rejected = mcp_call("trio_reply", conv_id=done.conv_id, repo_path=str(store.repo_root))
    assert rejected["error_code"] == "invalid_argument" and "Pass message" in rejected["error"]


def test_status_returns_compact_rows_and_optional_full_response_and_diff(store):
    text = "REVISE\n" + "x" * 700
    (store.repo_root / "tracked.txt").write_text("edited\n", encoding="utf-8")
    review = relay.review_diff(store, adapter_override=FakeAdapter(response=text)).conversation
    args = {"repo_path": str(store.repo_root), "conv_id": review.conv_id}
    detail = mcp_call("trio_status", **args)
    assert detail["summary"] == text and "last_response" not in detail
    assert set(detail) == {"conv_id", "status", "summary", "verdict", "repo"}
    assert store.response_path(review.conv_id).read_text(encoding="utf-8") == text
    full = mcp_call("trio_status", **args, full=True)
    assert full["last_response"] == text and "+edited" in full["diff_excerpt"] and full["diff_stat"]
    listing = mcp_call("trio_status", repo_path=args["repo_path"], full=True)
    assert listing["conversations"] == [{
        "conv_id": review.conv_id, "harness": "codex", "mode": "review", "role": "review",
        "status": "done", "verdict": "REVISE", "summary": text[:200],
    }]


def test_response_only_reads_sqlite_without_response_file_prompt_or_diff(store, monkeypatch):
    conv = save_running(store, "rev_sql")
    conv.mode, conv.status, conv.verdict = "review", "done", "PASS"
    conv.last_response = "PASS\n" + "a" * 10_000
    conv.diff_excerpt = "private diff"
    conv.original_prompt = "private prompt"
    store.save_conversation(conv)
    args = {"conv_id": conv.conv_id, "response_only": True, "repo_path": str(store.repo_root)}
    with patch.object(TrioStore, "get_conversation", side_effect=AssertionError("full read")):
        result = mcp_call("trio_status", **args)
    assert result == {
        "conv_id": conv.conv_id, "status": "done", "verdict": "PASS", "last_response": conv.last_response,
    }
    assert not store.response_path(conv.conv_id).exists()
    with closing(sqlite3.connect(store.db_path)) as db, db:
        db.execute("ALTER TABLE conversations DROP COLUMN diff_excerpt")
        db.execute("UPDATE conversations SET status='failed', error_code='failure', error='details'")
    assert mcp_call("trio_status", **args) == {**result, "status": "failed", "error_code": "failure", "error": "details"}
    assert mcp_call("trio_status", **args, full=True)["error_code"] == "invalid_argument"
    assert mcp_call("trio_status", repo_path=str(store.repo_root), response_only=True)["error_code"] == "invalid_argument"


def test_mcp_writes_and_replies_use_separate_wait_defaults(store, detached_worker, monkeypatch):
    user_roles("sync_wait_sec = 31\ndispatch_wait_sec = 7\n")
    monkeypatch.chdir(store.repo_root)
    (store.repo_root / "tracked.txt").write_text("edited\n", encoding="utf-8")
    waits = []

    def wait_for_job(store, conv_id, wait_sec, **kwargs):
        waits.append(wait_sec)
        return store.get_conversation(conv_id)

    monkeypatch.setattr(mcp_server, "wait_for_conversation", wait_for_job)
    for name, args in (("trio_ask", {"task": "technical"}), ("trio_ask", {"task": "review", "targets": []}),
                       ("trio_dispatch", {"worktree": False})):
        start = mcp_call(name, prompt="Run", **args)
        assert set(start) == {"conv_id", "status"}
        cid = start["conv_id"]
        assert worker.run_background_job(store.repo_root, cid, detached_worker[cid], FakeAdapter()) == 0
        assert mcp_call("trio_reply", conv_id=cid, message="Again")["status"] == "running"
    assert waits == [31, 31, 31, 31, 7, 7]


def test_agent_cli_round_trip_keeps_work_in_background(store, detached_worker, monkeypatch):
    monkeypatch.chdir(store.repo_root)
    runner_cli = CliRunner()

    def invoke(*args, code=0):
        result = runner_cli.invoke(cli.app, list(args))
        assert result.exit_code == code, (result.output, result.exception)
        return json.loads(result.stdout)

    def submit(*args):
        receipt = invoke(*args)
        assert receipt == {"conv_id": receipt["conv_id"], "status": "running"}
        assert receipt["conv_id"] in detached_worker
        return receipt["conv_id"]

    def finish(cid, text):
        adapter = FakeAdapter(response=text)
        assert worker.run_background_job(store.repo_root, cid, detached_worker[cid], adapter) == 0
        return adapter.calls[0]

    with patch.object(mcp_server, "wait_for_conversation", side_effect=AssertionError("unexpected wait")):
        cid = submit("ask", "Check", "--file", "tracked.txt")
        wid = submit("dispatch", "codex", "Edit", "--snapshot", "working")
        assert store.get_conversation(wid).snapshot == "working"
        rid = submit("review", "codex", "--file", "tracked.txt")
        assert all(store.get_conversation(job_id).peer == "codex" for job_id in (rid, wid))
        assert len(invoke("status", "--json")["conversations"]) == 3
        assert "baseline" in finish(cid, "First")["prompt"]
        assert invoke("result", cid)["summary"] == "First"
        assert submit("reply", cid, "Continue") == cid
        assert invoke("result", cid, "--response-only") == {"conv_id": cid, "status": "running"}
        assert "last_response" not in mcp_call("trio_status", conv_id=cid, full=True)
        assert finish(cid, "New answer")["session_id"] == "codex-session"
        finish(rid, "PASS\nFine")
        ids = [rid, "missing", wid, cid]
        batch = invoke("result", *ids, code=3)
        assert mcp_call("trio_status", conv_id=ids) == batch
        assert [item["conv_id"] for item in batch["results"]] == ids
        review, missing, pending, answered = batch["results"]
        assert review["verdict"] == "PASS" and missing["error_code"] == "not_found"
        assert pending == {"conv_id": wid, "status": "running"}
        assert answered["summary"] == "New answer"
        answers = invoke("result", rid, cid, "--response-only")
        assert answers == mcp_call("trio_status", conv_id=[rid, cid], response_only=True)
        assert [row["last_response"] for row in answers["results"]] == ["PASS\nFine", "New answer"]
        assert mcp_call("trio_status", conv_id=[wid], wait_sec=1)["error_code"] == "invalid_argument"
        for invalid in ([], [""], " "):
            assert mcp_call("trio_status", conv_id=invalid)["error_code"] == "invalid_argument"


def test_batch_previews_keep_long_answers_available_on_demand(store, monkeypatch):
    monkeypatch.chdir(store.repo_root)
    text = "Topic. " * 400
    conv = relay.ask_peer(store, prompt="Explain", adapter_override=FakeAdapter(response=text)).conversation
    waiting = save_running(store, "wrk_pending")
    ids = [conv.conv_id, waiting.conv_id]
    item, pending = mcp_call("trio_status", conv_id=ids)["results"]
    assert item == {"conv_id": ids[0], "status": "done", "truncated": True,
                    "summary": text[:300], "response_chars": len(text)}
    assert pending == {"conv_id": waiting.conv_id, "status": "running"}
    assert mcp_call("trio_status", conv_id=ids, response_only=True)["results"][0]["last_response"] == text
    assert mcp_call("trio_status", conv_id=ids[0])["summary"] == text.strip()


def test_peer_names_and_personal_preferences_stay_out_of_prompts(store, isolated_home, detached_worker, monkeypatch):
    monkeypatch.chdir(store.repo_root)
    cmd = CliRunner()
    defaults = cmd.invoke(cli.app, ["preferences"])
    assert defaults.exit_code == 0
    for peer in ("claude", "codex", "gemini", "agy-claude"):
        assert peer in defaults.stdout.lower()
    user_roles('[ask.codex]\nmodel = "codex-only"\n')
    preference = "实验设计优先用 Claude。"
    (isolated_home / ".trio-mcp" / "preferences.md").write_text(preference, encoding="utf-8")
    assert cmd.invoke(cli.app, ["preferences"]).stdout.strip() == preference

    def submit(*args):
        receipt = cmd.invoke(cli.app, ["ask", *args])
        assert receipt.exit_code == 0, receipt.output
        return store.get_conversation(json.loads(receipt.stdout)["conv_id"])

    # A single argument is always the full prompt, even when it matches a peer.
    plain = submit("claude")
    assert (plain.harness, plain.model, plain.original_prompt) == ("codex", "codex-only", "claude")
    for peer, expected in (("claude", "claude"), ("gemini", "agy"), ("agy-claude", "agy")):
        launched = submit(peer, "Check the study")
        tool = mcp_call("trio_ask", prompt="Check the study", to=peer)
        other = store.get_conversation(tool["conv_id"])
        assert launched.peer == other.peer == peer
        assert launched.harness == other.harness == expected
        assert launched.model == other.model != "codex-only"
        if expected == "agy":
            assert launched.model.startswith("gemini-" if peer == "gemini" else "claude-")
        assert launched.original_prompt == other.original_prompt == "Check the study"


def test_cli_explicit_sync_and_invalid_peer_combinations(store, detached_worker, monkeypatch):
    monkeypatch.chdir(store.repo_root)
    cmd = CliRunner()
    with patch.object(runner, "get_adapter", return_value=FakeAdapter("claude")) as adapter:
        for args in (["unknown", "Hi"], ["claude", "Hi", "--role", "design"],
                     ["claude", "Hi", "--to", "agy"], ["Hi", "--sync", "--bg"]):
            assert cmd.invoke(cli.app, ["ask", *args]).exit_code != 0
        adapter.assert_not_called()
        assert not detached_worker
        synced = cmd.invoke(cli.app, ["ask", "claude", "Hello", "--sync", "--json"])
        assert synced.exit_code == 0 and json.loads(synced.stdout)["turn"]["response_text"] == "Peer response"
        assert not detached_worker
        queued = cmd.invoke(cli.app, ["ask", "Hello", "--json"])
        assert queued.exit_code == 0 and json.loads(queued.stdout)["conversation"]["conv_id"] in detached_worker


def test_agent_cli_role_retry_and_structured_errors(store, detached_worker, monkeypatch):
    monkeypatch.chdir(store.repo_root)
    cmd = CliRunner()
    user_roles("[roles.second_opinion]\nenabled = false\n")
    blocked = cmd.invoke(cli.app, ["ask", "Hi", "--role", "second_opinion", "--bg"])
    assert blocked.exit_code == 1 and json.loads(blocked.stdout)["error_code"] == "invalid_argument"
    assert not detached_worker
    design = cmd.invoke(cli.app, ["ask", "Plan", "--role", "design", "--bg", "--json"])
    assert design.exit_code == 0
    assert json.loads(design.stdout)["conversation"]["role"] == "design"
    old = relay.ask_peer(store, prompt="Check", adapter_override=FakeAdapter()).conversation
    old.status, old.last_response = "failed", ""
    store.save_conversation(old)
    retried = cmd.invoke(cli.app, ["reply", old.conv_id, "--bg"])
    assert retried.exit_code == 0
    cid = json.loads(retried.stdout)["conv_id"]
    assert cid in detached_worker and store.get_conversation(cid).retry_of == old.conv_id
    unknown = cmd.invoke(cli.app, ["reply", "bad", "--bg"])
    assert unknown.exit_code == 3 and json.loads(unknown.stdout)["error_code"] == "not_found"


def test_mcp_default_launch_does_not_wait_even_with_progress_token(store, detached_worker):
    events = []

    async def progress(*args):
        events.append(args)

    async def call():
        async with connected_mcp_client() as client:
            repo = {"repo_path": str(store.repo_root)}
            args = dict(repo, prompt="Check")
            response = await client.call_tool("trio_ask", args, progress_callback=progress)
            data = json.loads(response.content[0].text)
            cid = data["conv_id"]
            batch = await client.call_tool("trio_status", dict(repo, conv_id=[cid]), progress_callback=progress)
            assert json.loads(batch.content[0].text)["results"] == [{"conv_id": cid, "status": "running"}]

    with patch.object(mcp_server, "wait_for_conversation", side_effect=AssertionError("unexpected wait")):
        asyncio.run(call())
    assert not events and len(detached_worker) == 1


def test_bundled_skill_install_preview_conflict_and_update(isolated_home, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(isolated_home / "codex"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    cmd = CliRunner()
    root = isolated_home / "codex" / "skills" / "trio"
    path = root / "SKILL.md"
    assert cmd.invoke(cli.app, ["setup-skill"]).exit_code == 0
    assert not root.exists()
    args = ["setup-skill", "--apply"]
    assert cmd.invoke(cli.app, args).exit_code == 0
    original = path.read_bytes()
    assert (root / "agents" / "openai.yaml").is_file()
    for host in (".claude", ".gemini/config"):
        assert (isolated_home / host / "skills" / "trio" / "SKILL.md").read_bytes() == original
    assert cmd.invoke(cli.app, args).exit_code == 0
    path.write_bytes(b"local edits")
    assert cmd.invoke(cli.app, args).exit_code != 0 and path.read_bytes() == b"local edits"
    assert cmd.invoke(cli.app, [*args, "--target", "codex", "--force"]).exit_code == 0
    assert path.read_bytes() == original


def test_cli_wait_compact_matches_mcp_and_bounds_warnings(store, monkeypatch):
    monkeypatch.chdir(store.repo_root)
    conv = relay.ask_peer(store, prompt="Check", adapter_override=FakeAdapter(response="z" * 4001)).conversation
    conv.warnings = ["warning" * 90] * 9
    store.save_conversation(conv)
    expected = mcp_call("trio_status", conv_id=conv.conv_id)
    assert expected["warnings"] == [("warning" * 90)[:300]] * 5 and "repo" not in expected
    result = CliRunner().invoke(cli.app, ["wait", conv.conv_id, "--compact"])
    assert result.exit_code == 0 and json.loads(result.output) == expected
    assert json.loads(CliRunner().invoke(cli.app, ["wait", conv.conv_id, "--json"]).output)["last_response"] == conv.last_response


def test_legacy_statuses_are_normalized_on_read(store):
    for conv_id, status, error in [
        ("legacy_active", "active", None),
        ("legacy_cleaned", "cleaned", None),
        ("legacy_timeout", "failed", "codex exited -1: [trio-mcp] Process timed out after 60s"),
    ]:
        conv = save_running(store, conv_id)
        with sqlite3.connect(store.db_path) as conn:
            conn.execute(
                "UPDATE conversations SET status=?, error=?, remote_session_id='saved', last_response='old output' WHERE conv_id=?",
                (status, error, conv.conv_id),
            )
    args = {"repo_path": str(store.repo_root)}
    active = mcp_call("trio_status", conv_id="legacy_active", full=True, **args)
    assert active["status"] == "done" and active["resumable"]
    assert active["last_response"] == "old output"
    assert not store.responses_dir.exists()
    cleaned = mcp_call("trio_status", conv_id="legacy_cleaned", full=True, **args)
    assert cleaned["status"] == "done" and "resumable" not in cleaned
    assert mcp_call("trio_status", conv_id="legacy_timeout", **args)["status"] == "timeout"


@pytest.mark.parametrize("has_trio_directory", [False, True])
def test_status_does_not_initialize_missing_state(store, has_trio_directory):
    if has_trio_directory:
        store.trio_dir.mkdir()
    repo_path = str(store.repo_root)
    assert mcp_call("trio_status", repo_path=repo_path)["conversations"] == []
    assert mcp_call("trio_status", conv_id="missing", repo_path=repo_path)["error_code"] == "not_found"
    cli_result = CliRunner().invoke(cli.app, ["status", "--repo", repo_path])
    assert cli_result.exit_code == 0
    assert store.trio_dir.exists() is has_trio_directory
    if has_trio_directory:
        assert list(store.trio_dir.iterdir()) == []


def test_status_projects_orphan_without_writing_state_or_logs(store, monkeypatch):
    conv = save_running(store, "wrk_orphan", pid=123)
    conv.run_id = "dispatch_wrk_orphan"
    store.save_conversation(conv)
    job = store.logs_dir / "wrk_orphan.job.json"
    job.write_text('{"status":"running"}', encoding="utf-8")
    before = {entry: entry.read_bytes() for entry in store.trio_dir.rglob("*") if entry.is_file()}
    monkeypatch.setattr(runner, "is_pid_alive", lambda pid: False)

    docs = {"repo_path": str(store.repo_root)}
    detail = mcp_call("trio_status", conv_id=conv.conv_id, wait_sec=1, **docs)
    listing = mcp_call("trio_status", **docs)
    waited = CliRunner().invoke(cli.app, ["wait", conv.conv_id, "--repo", docs["repo_path"]])
    assert waited.exit_code == 1 and "orphaned" in waited.stdout
    assert detail["status"] == listing["conversations"][0]["status"] == "failed"
    assert "orphaned" in detail["error"]
    assert {entry: entry.read_bytes() for entry in store.trio_dir.rglob("*") if entry.is_file()} == before
    assert store.get_conversation(conv.conv_id).status == "running"


@pytest.mark.parametrize("status,acceptance_exit,exit_code", [
    ("done", None, 0), ("done", 0, 0), ("done", 2, 1), ("failed", None, 1),
    ("timeout", None, 1), ("running", None, 2),
])
def test_cli_wait_reports_outcome(store, monkeypatch, status, acceptance_exit, exit_code):
    conv = save_running(store, "wrk_wait")
    conv.status = status
    conv.diff_stat = "tracked.txt | 2 +-"
    conv.last_summary = "\n".join(f"summary line {i}" for i in range(20))
    conv.last_response = "worker's full reply"
    if acceptance_exit is not None:
        # Also exercise old state that only stored the nested acceptance result.
        conv.acceptance = AcceptanceResult(cmd="python -m pytest", exit_code=acceptance_exit, tail="test output")
    store.save_conversation(conv)
    monkeypatch.chdir(store.repo_root)

    args = ["wait", conv.conv_id, "--timeout", "0"]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == exit_code, result.output
    assert f"conv_id: {conv.conv_id}  harness: codex  status: {status}" in result.stdout
    assert ("error_code: acceptance_failed" in result.stdout) == (acceptance_exit == 2)
    assert f"acceptance exit code: {acceptance_exit if acceptance_exit is not None else '-'}" in result.stdout
    assert conv.diff_stat in result.stdout and str(store.response_path(conv.conv_id)) in result.stdout
    assert "summary line 14\n" in result.stdout and "summary line 15" not in result.stdout

    result = CliRunner().invoke(cli.app, [*args, "--json"])
    assert result.exit_code == exit_code, result.output
    data = json.loads(result.stdout)
    assert data["last_response"] == conv.last_response and "summary line 19" in data["last_summary"]
    assert data["response_path"] == str(store.response_path(conv.conv_id))
    assert store.get_conversation(conv.conv_id).status == status


def test_cli_wait_unknown_id_or_repo(store):
    for repo in (store.repo_root, store.repo_root / "missing"):
        args = ["wait", "wrk_missing", "--repo", str(repo)]
        result = CliRunner().invoke(cli.app, [*args, "--json"])
        assert result.exit_code == 3
        legacy = json.loads(result.stdout)
        assert legacy == {"ok": False, "error_code": "not_found", "error": legacy["error"]}
        compact = CliRunner().invoke(cli.app, [*args, "--compact"])
        assert compact.exit_code == 3 and not compact.stderr
        assert json.loads(compact.stdout) == {
            "status": "failed", "conv_id": "wrk_missing", "error_code": "not_found", "error": legacy["error"],
        }
        plain = CliRunner().invoke(cli.app, args)
        assert plain.exit_code == 3 and plain.stderr.strip() == legacy["error"] and not plain.stdout
    assert not store.trio_dir.exists()


def test_cli_wait_polls_for_new_state(store, monkeypatch):
    conv = save_running(store, "wrk_wait")
    intervals = []

    def sleep(seconds):
        intervals.append(seconds)
        if len(intervals) == 2:
            conv.status = "done"
            store.save_conversation(conv)

    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: sum(intervals), sleep=sleep))
    result = CliRunner().invoke(cli.app, ["wait", conv.conv_id, "--repo", str(store.repo_root), "--interval", "2"])
    assert result.exit_code == 0
    assert intervals == [2, 2]


def test_wait_command_uses_bare_arguments_for_simple_paths(tmp_path, monkeypatch):
    root = Path(tmp_path.anchor) / "trio"
    python = root / "python.exe"
    launcher = root / "trio_wait.py"
    repo = root / "project"
    monkeypatch.setattr(formatting, "__file__", str(root / "trio_mcp" / "formatting.py"))
    monkeypatch.setattr(formatting, "sys", SimpleNamespace(executable=str(python)))

    command = formatting._wait_command(SimpleNamespace(repo_root=repo), "wrk_wait")
    assert command == f"{python.as_posix()} {launcher.as_posix()} --compact wrk_wait --repo {repo.as_posix()}"


def test_mcp_wait_command_runs_in_declared_shell_and_available_bash(store, tmp_path):
    bash = shutil.which("bash")
    if os.name == "nt":
        git_exec_path = Path(git(tmp_path, "--exec-path").stdout.strip())
        git_bash = git_exec_path.parents[2] / "bin" / "bash.exe"
        if git_bash.is_file():
            bash = str(git_bash)
    conv = save_running(store, "wrk_wait", os.getpid())
    status = mcp_call("trio_status", conv_id=conv.conv_id, repo_path=str(store.repo_root), full=True)
    conv.status = "done"
    store.save_conversation(conv)
    shells = [["powershell", "-NoProfile", "-Command"] if os.name == "nt" else ["sh", "-c"]]
    assert status["command_shell"] == shells[0][0]
    if bash and not subprocess.run([bash, "-c", ":"], capture_output=True, timeout=10, creationflags=CREATE_NO_WINDOW).returncode:
        shells.append([bash, "-c"])
    for shell in shells:
        completed = subprocess.run(
            [*shell, status["wait_cmd"]], cwd=tmp_path, capture_output=True, text=True,
            encoding="utf-8", timeout=20, creationflags=CREATE_NO_WINDOW,
        )
        assert completed.returncode == 0, completed.stderr
        assert json.loads(completed.stdout) == {"conv_id": conv.conv_id, "status": "done", "summary": ""}


def test_mcp_background_dispatch_and_reply_return_runnable_wait_command(tmp_path, detached_worker):
    repo = tmp_path / "repo with spaces"
    repo.mkdir()
    git(repo, "init")
    store = TrioStore(repo)
    args = {"repo_path": str(repo)}
    launched = mcp_call("trio_dispatch", prompt="Build", worktree=False, **args)
    assert launched["status"] == "running"

    def run_and_wait(launch):
        conv_id = launch["conv_id"]
        assert "wait_cmd" not in launch
        detail = mcp_call("trio_status", **args, conv_id=conv_id, full=True)
        assert worker.run_background_job(repo, conv_id, detached_worker[conv_id], FakeAdapter()) == 0
        wait_cmd = detail["wait_cmd"]
        assert "--compact" in wait_cmd
        command = ["powershell", "-NoProfile", "-Command", wait_cmd] if os.name == "nt" else ["sh", "-c", wait_cmd]
        completed = subprocess.run(
            command, cwd=tmp_path,
            capture_output=True, text=True, encoding="utf-8", timeout=20, creationflags=CREATE_NO_WINDOW,
        )
        assert completed.returncode == 0, completed.stderr
        assert json.loads(completed.stdout)["status"] == "done"

    run_and_wait(launched)
    replied = mcp_call("trio_reply", conv_id=launched["conv_id"], message="Continue", **args)
    assert replied["conv_id"] == launched["conv_id"]
    run_and_wait(replied)


def test_status_reads_checkpointed_legacy_wal_without_creating_sidecars(store):
    conv = save_running(store, "wrk_legacy_wal")
    with closing(sqlite3.connect(store.db_path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    before = {entry: entry.read_bytes() for entry in store.trio_dir.iterdir() if entry.is_file()}
    assert not any(path.name.endswith(("-wal", "-shm")) for path in before)
    project = {"repo_path": str(store.repo_root)}
    assert mcp_call("trio_status", conv_id=conv.conv_id, **project)["status"] == "running"
    assert mcp_call("trio_status", **project)["conversations"][0]["conv_id"] == conv.conv_id
    assert {entry: entry.read_bytes() for entry in store.trio_dir.iterdir() if entry.is_file()} == before


def test_status_does_not_checkpoint_an_active_legacy_wal(store):
    conv = save_running(store, "wrk_legacy_writer")
    with closing(sqlite3.connect(store.db_path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("UPDATE conversations SET last_summary='uncheckpointed' WHERE conv_id=?", (conv.conv_id,))
        writer.commit()
        before = {entry: entry.read_bytes() for entry in store.trio_dir.iterdir() if entry.is_file()}
        assert any(path.name.endswith("-wal") and data for path, data in before.items())
        result = mcp_call("trio_status", conv_id=conv.conv_id, repo_path=str(store.repo_root))
        assert result.get("error_code") == "operation_failed"
        assert {entry: entry.read_bytes() for entry in store.trio_dir.iterdir() if entry.is_file()} == before
    assert store.get_conversation(conv.conv_id).last_summary == "uncheckpointed"
    assert mcp_call("trio_status", conv_id=conv.conv_id, repo_path=str(store.repo_root), full=True)["summary"].startswith("Still running")


@pytest.mark.parametrize("status", ["done", "failed", "timeout"])
def test_worker_updates_job_log_and_cleans_temp(store, detached_worker, status):
    conv = relay.dispatch_peer(store, prompt="Build", background=True, use_worktree=False).conversation
    job = detached_worker[conv.conv_id]
    detail = mcp_call("trio_status", conv_id=conv.conv_id, repo_path=str(store.repo_root), full=True)
    assert detail["status"] == "queued" and "resumable" not in detail
    assert not Path(detail["response_path"]).exists()
    assert json.loads(job.read_text(encoding="utf-8"))["status"] == "queued"
    temp = store.trio_dir / "tmp" / conv.conv_id

    def run_turn(**kwargs):
        assert store.get_conversation(conv.conv_id).status == "running"
        assert json.loads(job.read_text(encoding="utf-8"))["status"] == "running"
        assert kwargs["extra_env"] == {name: str(temp) for name in ("TMP", "TEMP", "TMPDIR")}
        assert temp.is_dir()
        (temp / "scratch.txt").write_text("worker scratch", encoding="utf-8")
        return TurnResult(
            adapter_name="codex", ok=status == "done", timed_out=status == "timeout",
            response_text="Agent output", raw_error=None if status == "done" else "first error\nsecond line",
        )

    rc = worker.run_background_job(store.repo_root, conv.conv_id, job, adapter_override=SimpleNamespace(
        name="codex", run_turn=run_turn,
    ))
    assert rc == (0 if status == "done" else 1)
    final = store.get_conversation(conv.conv_id)
    assert final.status == status and final.last_response == "Agent output" and not temp.exists()
    assert Path(detail["response_path"]).read_text(encoding="utf-8") == "Agent output"
    payload = json.loads(job.read_text(encoding="utf-8"))
    assert (payload["status"], payload["finished_at"]) == (status, final.updated_at)
    line = (store.logs_dir / f"{conv.conv_id}.worker.log").read_text(encoding="utf-8").splitlines()[-1]
    assert line == (f"DONE {final.updated_at}" if status == "done" else f"FAILED {final.updated_at} first error second line")


def test_worker_temp_cleanup_failure_is_logged(store, caplog):
    with patch.object(runner.shutil, "rmtree", side_effect=PermissionError("locked")):
        result = relay.dispatch_peer(store, prompt="Build", use_worktree=False, adapter_override=FakeAdapter())
    assert result.conversation.status == "done"
    assert "Could not remove worker temporary directory" in caplog.text and "locked" in caplog.text


def test_worker_temp_cleanup_removes_read_only_git_objects(store):
    objects = store.tmp_dir / "wrk_readonly" / ".git" / "objects" / "01"
    objects.mkdir(parents=True)
    blob = objects / "aabbcc"
    blob.write_bytes(b"git object")
    blob.chmod(stat.S_IREAD)
    runner.remove_worker_temp(store, "wrk_readonly")
    assert not (store.tmp_dir / "wrk_readonly").exists()


@pytest.mark.parametrize("original_path", [False, True])
def test_detached_worker_passes_clean_env_to_the_cli(store, tmp_path, monkeypatch, original_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "stub_codex.py"
    stub.write_text(
        "import json, os, pathlib\n"
        "temp = pathlib.Path(os.environ['TEMP'])\n"
        "(temp / 'stub-scratch').touch()\n"
        "text = json.dumps([os.environ.get(k) for k in ('TMP', 'TEMP', 'TMPDIR', 'PYTHONPATH', 'TRIO_ORIGINAL_PYTHONPATH')])\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': text}}))\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        (bin_dir / "codex.cmd").write_text(f'@"{sys.executable}" "{stub}"\n', encoding="utf-8")
    else:
        command = bin_dir / "codex"
        command.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(stub))}\n", encoding="utf-8")
        command.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    project_path = str(tmp_path / "project python libraries")
    if original_path:
        monkeypatch.setenv("PYTHONPATH", project_path)
    else:
        monkeypatch.delenv("PYTHONPATH", raising=False)

    launch = relay.dispatch_peer(store, prompt="Run the stub", background=True, use_worktree=False).conversation
    conv = wait_for_worker(store, launch.conv_id)
    assert conv.status == "done", conv.error
    temp = store.tmp_dir / conv.conv_id
    assert json.loads(conv.last_response) == [str(temp)] * 3 + [project_path if original_path else None, None]
    assert not temp.exists()
    assert store.response_path(conv.conv_id).read_text(encoding="utf-8") == conv.last_response
    log = store.logs_dir / f"{conv.conv_id}.worker.log"
    assert log.read_text(encoding="utf-8").splitlines()[-1] == f"DONE {conv.updated_at}"


def test_harness_env_filters_only_the_trio_source_path(monkeypatch, tmp_path):
    original = os.pathsep.join((str(tmp_path), "", "relative/lib"))
    source = str(Path(relay.__file__).resolve().parents[1])
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join((source, original, source)))
    assert build_clean_env()["PYTHONPATH"] == original
    assert "PYTHONPATH" not in build_clean_env({"PYTHONPATH": source})


@pytest.mark.parametrize("harness,message,stderr,returncode,is_limit", [
    ("claude", "You've hit your session limit · resets 12:50pm (America/Halifax)", "", 0, True),
    ("claude", "Usage limit · resets tomorrow", "", 0, True),
    ("codex", "You've hit your usage limit", "", 0, True),
    ("codex", "", "ERROR: rate limit reached\nRetry after 12:50pm", 1, True),
    ("codex", "   ", "ERROR: rate limit reached", 0, True),
    ("codex", None, "ERROR: rate limit reached", 0, True),
    ("codex", "Done. Tests pass.", "ERROR: rate limit reached", 0, False),
    ("agy", "RESOURCE_EXHAUSTED", "", 0, True),
    ("agy", "", "API error: quota exceeded", 1, True),
    ("codex", "", "", 429, True),
    ("codex", "Rate limit reached is a string in the fixture. " * 12, "", 0, False),
    ("codex", "The docs explain what to do when a rate limit is reached.", "", 0, False),
])
def test_harness_limit_notices_are_failed_turns(store, inline_worker, harness, message, stderr, returncode, is_limit):
    event = {
        "claude": {"type": "result", "result": message},
        "codex": {"type": "item.completed", "item": {"type": "agent_message", "text": message}}
        if message is not None else {"type": "thread.started", "thread_id": "codex-session"},
        "agy": {"event": "result", "result": {"status": "SUCCESS", "response": message}},
    }[harness]
    module = {"claude": claude, "codex": codex, "agy": agy}[harness]
    lookup = "find_agy_binary" if harness == "agy" else "resolve_cli_command"
    binary = harness if harness == "agy" else ([harness], harness)
    process = ProcessResult(returncode, json.dumps(event), stderr, 0)
    with patch.object(module, lookup, return_value=binary), patch.object(module, "run_cli_subprocess", return_value=process):
        user_roles(f'[roles.technical]\nbackend = "{harness}"')
        result = mcp_call("trio_ask", task="technical", prompt="Review options", repo_path=str(store.repo_root))
    assert (result["status"], result.get("error_code")) == (("failed", "host_limit") if is_limit else ("done", None))
    if "12:50pm" in (message or "") + stderr:
        assert "12:50pm" in result["error"]


@pytest.mark.parametrize("edit_kind", [None, "tracked", "ignored", "staged"])
def test_retry_in_place_host_limit_requires_no_changes(store, inline_worker, edit_kind):
    repo = store.repo_root
    (repo / ".git/info/exclude").write_text("ignored.out\n", encoding="utf-8")
    adapter = FakeAdapter()

    def limit(**kwargs):
        if edit_kind == "staged":
            stage_index_only_edit(kwargs["cwd"])
        elif edit_kind:
            path = "ignored.out" if edit_kind == "ignored" else "tracked.txt"
            (kwargs["cwd"] / path).write_text("changed\n", encoding="utf-8")
        return TurnResult(adapter_name="codex", ok=False, raw_error="Usage limit", error_code="host_limit")

    with patch.object(adapter, "run_turn", side_effect=limit):
        conv = relay.dispatch_peer(store, prompt="Original prompt", use_worktree=False, adapter_override=adapter).conversation
    assert conv.diff_status == ("changed" if edit_kind else "clean")
    args = {"conv_id": conv.conv_id, "repo_path": str(repo)}
    with patch("trio_mcp.runner.get_adapter", return_value=adapter):
        result = mcp_call("trio_reply", **args)
    if edit_kind:
        assert result.get("error_code") == "invalid_argument" and not adapter.calls
    else:
        retried = store.get_conversation(result["conv_id"])
        assert (retried.retry_of, result["status"], retried.cwd) == (conv.conv_id, "done", conv.cwd)
        assert adapter.calls[0]["prompt"] == "Original prompt" and adapter.calls[0]["session_id"] is None


def test_retry_can_recover_a_legacy_background_prompt(store):
    conv = save_running(store, "wrk_legacy")
    conv.mode = "ask"
    store.save_conversation(conv)
    store.fail_running_worker(conv.conv_id, None, "failed")
    job = store.logs_dir / f"ask_{conv.conv_id}.job.json"
    job.write_text(json.dumps({"prompt": "Recover me"}), encoding="utf-8")
    adapter = FakeAdapter()
    retry = relay.retry_peer(store, conv_id=conv.conv_id, background=False, adapter_override=adapter)
    assert retry.conversation.retry_of == conv.conv_id
    assert adapter.calls[0]["prompt"] == "Recover me"


def test_retry_replays_legacy_done_ask_with_empty_response(store, inline_worker):
    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id="conv_legacy_empty", harness="agy", mode="ask",
        cwd=str(store.repo_root), status="done", remote_session_id="old-agy-session",
        created_at=now, updated_at=now,
    )
    store.save_conversation(conv)
    job = store.logs_dir / f"ask_{conv.conv_id}.job.json"
    job.write_text(json.dumps({"prompt": "Read this source"}), encoding="utf-8")

    adapter = FakeAdapter("agy")
    with patch("trio_mcp.runner.get_adapter", return_value=adapter):
        retry = mcp_call("trio_reply", conv_id=conv.conv_id, repo_path=str(store.repo_root))
    assert store.get_conversation(retry["conv_id"]).retry_of == conv.conv_id
    assert (retry["status"], retry.get("error_code")) == ("done", None)
    assert retry["conv_id"] != conv.conv_id
    assert (adapter.calls[0]["prompt"], adapter.calls[0]["session_id"]) == ("Read this source", None)
    assert store.get_conversation(conv.conv_id) == conv


@pytest.mark.parametrize("status", ["done", "failed"])
def test_retry_rejects_legacy_in_place_dispatch_with_unrecorded_changes(store, status):
    conv = save_running(store, "wrk_legacy_edits")
    conv.status = status
    conv.original_prompt = "Repeat only if safe"
    store.save_conversation(conv)
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("UPDATE conversations SET dispatch_details=NULL WHERE conv_id=?", (conv.conv_id,))
    path = store.repo_root / "tracked.txt"
    path.write_text("previous worker edits\n", encoding="utf-8")
    adapter = FakeAdapter()
    with patch("trio_mcp.runner.get_adapter", return_value=adapter):
        retry = mcp_call("trio_reply", conv_id=conv.conv_id, repo_path=str(store.repo_root))
    assert retry.get("error_code") == "invalid_argument"
    assert "Cannot retry in-place dispatch" in retry["error"] and "Inspect the checkout" in retry["error"]
    assert adapter.calls == [] and len(store.list_conversations()) == 1
    assert path.read_text(encoding="utf-8") == "previous worker edits\n"


def test_retry_accepts_a_worktree_dispatch_with_a_verified_clean_diff(store):
    (store.repo_root / "tracked.txt").write_text("snapshot content\n", encoding="utf-8")
    first = relay.dispatch_peer(
        store, prompt="Original prompt", snapshot="working", adapter_override=FakeAdapter(response=""),
    ).conversation
    assert (first.status, first.diff_status) == ("failed", "clean")
    assert first.snapshot_sha != first.base_sha
    adapter = FakeAdapter()
    retried = relay.retry_peer(store, conv_id=first.conv_id, background=False, adapter_override=adapter).conversation
    assert (retried.status, retried.retry_of) == ("done", first.conv_id)
    assert adapter.calls[0]["prompt"] == "Original prompt"
    assert adapter.calls[0]["session_id"] is None


@pytest.mark.parametrize("status", ["failed", "timeout", "done"])
def test_retry_rejects_clean_in_place_dispatch_regardless_of_status(store, status):
    conv = relay.dispatch_peer(
        store, prompt="Original", use_worktree=False, adapter_override=FakeAdapter(response=""),
    ).conversation
    conv.status = status
    store.save_conversation(conv)
    with patch("trio_mcp.runner.get_adapter") as adapter:
        result = mcp_call("trio_reply", conv_id=conv.conv_id, repo_path=str(store.repo_root))
    assert result.get("error_code") == "invalid_argument" and "Inspect the checkout" in result["error"]
    adapter.assert_not_called()


@pytest.mark.parametrize("problem", ["saved", "unverified", "index", "untracked", "unstaged"])
def test_retry_requires_both_saved_and_current_worktree_to_be_clean(store, problem):
    def fail(**kwargs):
        if problem == "saved":
            (kwargs["cwd"] / "tracked.txt").write_text("partially finished edit\n", encoding="utf-8")
        return TurnResult(adapter_name="codex", ok=False, raw_error="Previous failure")

    adapter = FakeAdapter()
    with patch.object(adapter, "run_turn", side_effect=fail):
        first = relay.dispatch_peer(store, prompt="Original", adapter_override=adapter).conversation
    cwd = Path(first.cwd)
    assert first.status == "failed"
    if problem == "saved":
        assert first.diff_status == "changed"
        (cwd / "tracked.txt").write_bytes((store.repo_root / "tracked.txt").read_bytes())
        assert not git(cwd, "status", "--porcelain", "--untracked-files=all").stdout
    else:
        assert first.diff_status == "clean"
        if problem == "unverified":
            first.diff_status = "unknown"
            store.save_conversation(first)
        elif problem == "index":
            stage_index_only_edit(cwd)
        elif problem == "untracked":
            (cwd / "new.txt").touch()
        elif problem == "unstaged":
            (cwd / "tracked.txt").write_text("current edit\n", encoding="utf-8")

    with patch("trio_mcp.runner.get_adapter") as launched:
        result = mcp_call("trio_reply", conv_id=first.conv_id, repo_path=str(store.repo_root))
    assert result.get("error_code") == "invalid_argument"
    expected_error = {
        "saved": "saved diff contains changes",
        "unverified": "verified clean saved diff",
    }.get(problem, "worktree has changes")
    assert expected_error in result["error"]
    assert len(store.list_conversations()) == 1
    launched.assert_not_called()


def test_agy_read_only_retry_gets_fresh_scratch_and_permissions(store, detached_worker):
    failed_output = '{"event":"result","result":{"status":"SUCCESS","response":"","conversation_id":"old"}}'
    passed_output = '{"event":"result","result":{"status":"SUCCESS","response":"Done","conversation_id":"new"}}'
    with (
        patch.object(agy, "find_agy_binary", return_value="agy"),
        patch.object(agy, "run_cli_subprocess", side_effect=[
            ProcessResult(0, failed_output, "", 0), ProcessResult(0, passed_output, "", 0),
        ]) as run,
    ):
        first = relay.ask_peer(store, prompt="Research", to="agy").conversation
        assert first.error_code == "empty_response"
        old_scratch = Path(first.cwd)
        (old_scratch / "original.txt").write_text("original", encoding="utf-8")
        retry = relay.retry_peer(store, conv_id=first.conv_id).conversation
        new_scratch = store.scratch_ctx_dir / retry.conv_id
        assert Path(retry.cwd) == new_scratch and new_scratch != old_scratch
        assert list(new_scratch.iterdir()) == []
        assert worker.run_background_job(store.repo_root, retry.conv_id, detached_worker[retry.conv_id]) == 0

    kwargs = run.call_args.kwargs
    argv = kwargs["argv"]
    assert kwargs["cwd"] == new_scratch and "--resume" not in argv
    assert kwargs["extra_env"] == dict.fromkeys(("TMP", "TEMP", "TMPDIR"), str(new_scratch))
    assert json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"] == [
        f"write_file({new_scratch.as_posix()})",
    ]
    assert (old_scratch / "original.txt").read_text(encoding="utf-8") == "original"
    assert store.get_conversation(retry.conv_id).remote_session_id == "new"


def test_mcp_windows_write_opt_out_per_harness(store, inline_worker, isolated_home):
    args = {"repo_path": str(store.repo_root), "prompt": "Build", "worktree": False}
    adapter = FakeAdapter("agy")
    windows = SimpleNamespace(**{**vars(os), "name": "nt"})
    with patch.object(delivery, "os", windows), patch("trio_mcp.runner.get_adapter", return_value=adapter):
        user_roles('[roles.implementation]\nbackend = "agy"')
        launched = mcp_call("trio_dispatch", **args)
        assert launched["status"] == "done"
        opt_out = "[dispatch.agy]\nallow_unsandboxed_write = false\n"
        user_roles(opt_out + '[roles.implementation]\nbackend = "agy"')
        assert mcp_call("trio_dispatch", **args)["error_code"] == "permission_denied"
        user_roles(opt_out + '[roles.implementation]\nbackend = "claude"')
        assert mcp_call("trio_dispatch", **args)["status"] == "done"
        assert mcp_call("trio_dispatch", to="agy-claude", **args)["error_code"] == "permission_denied"
        for message in ("Continue", None):
            retry = mcp_call("trio_reply", repo_path=args["repo_path"], conv_id=launched["conv_id"], message=message)
            assert retry["error_code"] == "permission_denied"


def test_cleanup_succeeds_after_worker_branch_merged_into_main(store):
    conv = relay.dispatch_peer(store, prompt="Edit", adapter_override=FakeAdapter(edit=commit_edit)).conversation
    blocked = relay.cleanup_worktree(store, conv.conv_id)
    assert not blocked["cleaned"] and blocked["ahead_commits"] == 1

    git(store.repo_root, "merge", "--ff-only", conv.branch_name)
    cleaned = relay.cleanup_worktree(store, conv.conv_id)
    assert cleaned["cleaned"] and cleaned["removed_worktree"] and cleaned["deleted_branch"]
    final = store.get_conversation(conv.conv_id)
    assert final.status == "done" and final.cleaned and not final.resumable


def test_working_snapshot_and_three_way_delivery_preserve_the_callers_index(store, inline_worker):
    repo = store.repo_root
    lines = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
    (repo / "shared.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (repo / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
    (repo / "asset.bin").write_bytes(b"\x00original")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Add patch fixtures")
    git(repo, "config", "core.trustctime", "false")
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "tracked.txt").write_text("staged caller edit\n", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    (repo / "tracked.txt").write_text("unstaged caller edit\n", encoding="utf-8")
    (repo / "asset.bin").write_bytes(b"\x00caller")
    (repo / "private.ignored").write_text("ignored file", encoding="utf-8")
    (repo / "draft.txt").write_text("caller draft\n", encoding="utf-8")
    (repo / "overlay-only.txt").write_text("only in the caller overlay\n", encoding="utf-8")

    def edit(cwd):
        assert git(cwd, "status", "--porcelain").stdout == ""
        assert git(cwd, "log", "-1", "--format=%s").stdout.strip() == "trio snapshot"
        assert (cwd / "tracked.txt").read_text(encoding="utf-8") == "unstaged caller edit\n"
        assert (cwd / "asset.bin").read_bytes() == b"\x00caller"
        assert (cwd / "overlay-only.txt").is_file()
        assert not (cwd / "private.ignored").exists()
        (cwd / "shared.txt").write_text("\n".join([*lines[:-1], "worker end"]) + "\n", encoding="utf-8")
        git(cwd, "add", "shared.txt")
        git(cwd, "commit", "-m", "Worker commit")
        (cwd / "draft.txt").write_text("caller draft\nworker addition\n", encoding="utf-8")
        asset = cwd / "asset.bin"
        index = Path(git(cwd, "rev-parse", "--path-format=absolute", "--git-path", "index").stdout.strip())
        original = asset.stat()
        asset.write_bytes(b"\x00worker")
        os.utime(asset, ns=(original.st_atime_ns, original.st_mtime_ns))
        os.utime(index, ns=(original.st_atime_ns, original.st_mtime_ns))
        (cwd / "worker note.txt").write_text("new worker file\n", encoding="utf-8")

    args = {"repo_path": str(repo)}
    with patch("trio_mcp.runner.get_adapter", return_value=FakeAdapter(edit=edit)):
        result = mcp_call("trio_dispatch", prompt="Edit", **args)
    assert result["status"] == "done", result
    conv_id = result["conv_id"]
    status = mcp_call("trio_status", conv_id=conv_id, full=True, **args)
    saved = store.get_conversation(conv_id)
    assert saved.base_sha == head
    assert saved.snapshot_sha != head and len(saved.snapshot_overlay_hash) == 64
    assert status["changed_paths"] == ["asset.bin", "draft.txt", "shared.txt", "worker note.txt"]
    assert "+worker addition" in status["diff_excerpt"]
    cli_diff = CliRunner().invoke(cli.app, ["diff", conv_id, "--repo", str(repo)])
    assert cli_diff.exit_code == 0 and "+worker end" in cli_diff.output
    assert "overlay-only.txt" not in status["diff_stat"] + status["diff_excerpt"] + cli_diff.output
    assert "tracked.txt" not in status["diff_stat"] + cli_diff.output

    (repo / "shared.txt").write_text("\n".join(["caller start", *lines[1:]]) + "\n", encoding="utf-8")
    before_index = git(repo, "diff", "--cached").stdout
    delivered = mcp_call("trio_apply", conv_id=conv_id, **args)
    assert delivered["status"] == "done", delivered
    assert delivered["changed_paths"] == status["changed_paths"]
    assert (repo / "shared.txt").read_text(encoding="utf-8").splitlines() == [
        "caller start", *lines[1:-1], "worker end",
    ]
    assert (repo / "draft.txt").read_text(encoding="utf-8") == "caller draft\nworker addition\n"
    assert (repo / "worker note.txt").read_text(encoding="utf-8") == "new worker file\n"
    assert (repo / "asset.bin").read_bytes() == b"\x00worker"
    assert git(repo, "diff", "--cached").stdout == before_index
    assert git(repo, "rev-parse", "HEAD").stdout.strip() == head


@pytest.mark.parametrize("directory_overrides", [False, True])
def test_internal_git_ignores_inherited_repository_overrides(store, monkeypatch, directory_overrides):
    repo = store.repo_root
    (repo / "pre-staged.txt").write_bytes(b"intentionally staged\n")
    git(repo, "add", "pre-staged.txt")
    (repo / "snapshot-only.txt").write_bytes(b"untracked in caller\n")
    index = repo / ".git" / "index"
    index_before = index.read_bytes()
    monkeypatch.setenv("GIT_INDEX_FILE", str(index))
    if directory_overrides:
        fake_git_dir = repo / ".git" / "unrelated"
        for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"):
            monkeypatch.setenv(name, str(fake_git_dir))
        monkeypatch.setenv("GIT_WORK_TREE", str(repo))

    def edit(cwd):
        assert (cwd / "snapshot-only.txt").read_bytes() == b"untracked in caller\n"
        (cwd / "worker.txt").write_bytes(b"worker only\n")

    conv = relay.dispatch_peer(store, prompt="Edit", snapshot="working", adapter_override=FakeAdapter(edit=edit)).conversation
    assert conv.status == "done", conv.error
    assert conv.changed_paths == ["worker.txt"]
    assert index.read_bytes() == index_before
    result = relay.apply_worktree(store, conv.conv_id)
    assert result["ok"] and result["files_touched"] == ["worker.txt"], result
    assert index.read_bytes() == index_before
    assert (repo / "worker.txt").read_bytes() == b"worker only\n"


@pytest.mark.parametrize(("first", "last"), [(b"first\n", b"last\n"), (b"first\r\n", b"last\r\n")])
def test_apply_preserves_caller_line_endings_with_autocrlf(store, first, last):
    repo = store.repo_root
    git(repo, "config", "core.autocrlf", "true")
    target = repo / "tracked.txt"
    target.write_bytes(b"first\nchange this\nlast\n")
    git(repo, "add", "tracked.txt")
    git(repo, "commit", "-m", "Add line endings fixture")
    target.write_bytes(first + b"change this\n" + last)

    def edit(cwd):
        changed = cwd / "tracked.txt"
        changed.write_bytes(changed.read_bytes().replace(b"change this", b"worker change"))

    conv = relay.dispatch_peer(store, prompt="Edit one line", adapter_override=FakeAdapter(edit=edit)).conversation
    assert conv.status == "done", conv.error
    applied = relay.apply_worktree(store, conv.conv_id)
    assert applied["ok"] and applied["files_touched"] == ["tracked.txt"], applied
    assert target.read_bytes() == first + b"worker change\n" + last


def test_apply_refuses_conflicts_without_touching_files_or_index(store):
    repo = store.repo_root

    def edit(cwd):
        (cwd / "tracked.txt").write_text("worker conflict\n", encoding="utf-8")
        (cwd / "added.txt").write_text("could apply cleanly\n", encoding="utf-8")

    conv = relay.dispatch_peer(store, prompt="Edit", adapter_override=FakeAdapter(edit=edit)).conversation
    (repo / "tracked.txt").write_text("caller conflict\n", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    result = mcp_call("trio_apply", conv_id=conv.conv_id, repo_path=str(repo))
    assert result["status"] == "failed" and "cleanly" in result["error"] and "changed_paths" not in result
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "caller conflict\n"
    assert not (repo / "added.txt").exists()
    assert git(repo, "status", "--porcelain").stdout == "M  tracked.txt\n"


def test_apply_delivers_a_worker_rename_without_staging_it(store):
    repo = store.repo_root
    adapter = FakeAdapter(edit=lambda cwd: git(cwd, "mv", "tracked.txt", "renamed.txt"))
    conv = relay.dispatch_peer(store, prompt="Rename", adapter_override=adapter).conversation
    result = CliRunner().invoke(cli.app, ["apply", conv.conv_id, "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["files_touched"] == ["renamed.txt", "tracked.txt"]
    assert not (repo / "tracked.txt").exists()
    assert git(repo, "diff", "--cached").stdout == ""
    assert (repo / "renamed.txt").read_text(encoding="utf-8") == "baseline\n"


@pytest.mark.parametrize("directory_before", [False, True])
def test_apply_delivers_file_directory_transitions(store, directory_before):
    repo = store.repo_root
    original = repo / "shape"
    if directory_before:
        original.mkdir()
        (original / "before.txt").write_text("before\n", encoding="utf-8")
    else:
        original.write_text("before\n", encoding="utf-8")
    git(repo, "add", "shape")
    git(repo, "commit", "-m", "Add path shape fixture")

    def edit(cwd):
        path = cwd / "shape"
        if directory_before:
            (path / "before.txt").unlink()
            path.rmdir()
            path.write_text("after\n", encoding="utf-8")
        else:
            path.unlink()
            path.mkdir()
            (path / "after.txt").write_text("after\n", encoding="utf-8")

    conv = relay.dispatch_peer(store, prompt="Replace", adapter_override=FakeAdapter(edit=edit)).conversation
    result = relay.apply_worktree(store, conv.conv_id)
    assert result["ok"], result
    assert result["files_touched"] == ["shape", f"shape/{'before' if directory_before else 'after'}.txt"]
    destination = original if directory_before else original / "after.txt"
    assert destination.read_text(encoding="utf-8") == "after\n"


def test_working_snapshot_warns_and_skips_large_untracked_files(store, inline_worker, monkeypatch):
    store.init_workspace()
    repo = store.repo_root
    (store.trio_dir / "roles.toml").write_text("[dispatch]\nsnapshot_max_mb = 0\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("one or more bytes", encoding="utf-8")
    (repo / "a-large.bin").write_bytes(b"\0" * (1024 * 1024))
    (repo / "z-empty.txt").touch()
    (repo / "tracked.txt").write_text("tracked overlay\n", encoding="utf-8")
    adapter = FakeAdapter()
    with patch.object(runner, "get_adapter", return_value=adapter):
        result = mcp_call("trio_dispatch", prompt="No room", repo_path=str(repo))
    skipped = ["a-large.bin", "untracked.txt"]
    assert result["status"] == "done"
    assert len(result["warnings"]) == 1 and all(path in result["warnings"][0] for path in skipped)
    status = mcp_call("trio_status", conv_id=result["conv_id"], repo_path=str(repo), full=True)
    assert store.get_conversation(result["conv_id"]).snapshot_skipped_paths == skipped and status["warnings"] == result["warnings"]
    cwd = Path(status["worktree_path"])
    assert (cwd / "z-empty.txt").is_file()
    assert (cwd / "tracked.txt").read_text(encoding="utf-8") == "tracked overlay\n"
    assert all(not (cwd / path).exists() for path in skipped)
    (store.trio_dir / "roles.toml").write_text("[dispatch]\nsnapshot_max_mb = 1\n", encoding="utf-8")
    conv = relay.dispatch_peer(store, prompt="Room", snapshot="working", adapter_override=adapter).conversation
    assert conv.status == "done" and conv.snapshot_skipped_paths == ["a-large.bin"]
    assert (Path(conv.cwd) / "untracked.txt").is_file()
    assert conv.diff_stat == "" and conv.changed_paths == []
    assert relay.cleanup_worktree(store, conv.conv_id)["cleaned"]


def test_review_explicit_untracked_files_and_baseline(store, inline_worker, tmp_path):
    repo = store.repo_root
    content = "intro\n" + "x" * 17000 + "\nlast line must reach the reviewer\n"
    (repo / "draft.md").write_text(content, encoding="utf-8")
    (repo / "tracked.txt").write_text("irrelevant change\n", encoding="utf-8")
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    (baseline / "draft.md").write_text("old draft\n", encoding="utf-8")
    (baseline / "removed.md").write_text("old removed content\n", encoding="utf-8")
    (repo / "added.md").write_text("new file\n", encoding="utf-8")
    reviewer = FakeAdapter(response="PASS")
    with patch("trio_mcp.runner.get_adapter", return_value=reviewer):
        full = mcp_call("trio_ask", task="review", prompt="Review the draft", repo_path=str(repo), targets="draft.md")
        compared = relay.review_diff(
            store, files=[str(repo / "draft.md"), "added.md", "removed.md"],
            baseline_dir=baseline, adapter_override=reviewer,
        )
        invalid = mcp_call("trio_ask", task="review", prompt="Review the draft", repo_path=str(repo), targets="../baseline/draft.md")
    assert full["verdict"] == compared.verdict == "PASS"
    assert content in reviewer.calls[0]["prompt"]
    assert all("irrelevant change" not in call["prompt"] and call["sandbox"] == "read-only" for call in reviewer.calls)
    diff = reviewer.calls[1]["prompt"]
    assert "-old draft" in diff and "+last line must reach the reviewer" in diff
    assert "--- /dev/null\n+++ b/added.md" in diff and "--- a/removed.md\n+++ /dev/null" in diff
    assert invalid["error_code"] == "invalid_argument"


@pytest.mark.parametrize("with_baseline", [False, True])
def test_review_files_reads_bounded_prefixes_and_reports_truncation(store, tmp_path, monkeypatch, with_baseline):
    path = store.repo_root / "huge.txt"
    path.write_bytes(b"a" * 2_000_000 + b"UNREAD END")
    baseline = tmp_path / "baseline" if with_baseline else None
    if baseline:
        baseline.mkdir()
        (baseline / path.name).write_bytes(b"a" * 2_000_000 + b"DIFFERENT END")
    original_open = Path.open
    reads = []

    @contextmanager
    def bounded_open(file_path, *args, **kwargs):
        with original_open(file_path, *args, **kwargs) as file:
            def read(size=-1):
                assert 0 < size <= 262_145
                reads.append(size)
                return file.read(size)
            yield SimpleNamespace(read=read)

    monkeypatch.setattr(Path, "open", bounded_open)
    stat, excerpt = workspace.review_files(store.repo_root, [path.name], baseline)
    assert stat == path.name and "[TRUNCATED " in excerpt
    assert len(excerpt.encode("utf-8")) < 300_000
    assert "UNREAD END" not in excerpt and "DIFFERENT END" not in excerpt
    assert reads == [262_145] * (2 if with_baseline else 1)
    if with_baseline:
        assert "identical content in the reviewed prefixes" in excerpt
        assert "baseline after 262144 bytes" in excerpt


@pytest.mark.parametrize("mode", ["files", "baseline", "review", "combined_workers", "mcp"])
def test_review_diff_bounds_combined_review_prompts(store, tmp_path, inline_worker, mode):
    paths = [f"huge_{i}.txt" for i in range(7)]
    for name in paths:
        (store.repo_root / name).write_text("界" * 800_000 + "UNREAD END", encoding="utf-8")
    reviewer = FakeAdapter(response="PASS")
    kwargs = {"files": paths}
    if mode == "baseline":
        baseline = tmp_path / "baseline"
        baseline.mkdir()
        for name in paths:
            (baseline / name).write_text("old\n", encoding="utf-8")
        kwargs["baseline_dir"] = baseline
    elif mode in {"review", "combined_workers"}:
        kwargs = {"review": paths}
        if mode == "combined_workers":
            for i in range(5):
                conv = save_running(store, f"worker_{i}")
                conv.status = "done"
                store.save_conversation(conv)
            kwargs["review"] = [f"worker_{i}" for i in range(5)]
    with patch.object(runner, "get_adapter", return_value=reviewer):
        if mode == "mcp":
            result = mcp_call("trio_ask", task="review", prompt="Review", targets=paths, repo_path=str(store.repo_root))
            conv = store.get_conversation(result["conv_id"])
        else:
            conv = relay.review_diff(store, adapter_override=reviewer, **kwargs).conversation
    assert len(conv.diff_excerpt) <= 64_000 and "[TRUNCATED diff" in conv.diff_excerpt
    assert len(reviewer.calls[0]["prompt"].encode("utf-8")) < 300_000
    assert "UNREAD END" not in reviewer.calls[0]["prompt"]
    if mode == "combined_workers":
        assert len(delivery.capture_git_diff(store.repo_root)[1]) == 16_000


def test_mcp_review_combines_worker_diffs_and_files_and_replies_in_review_mode(store, inline_worker):
    target = relay.dispatch_peer(store, prompt="Edit", adapter_override=FakeAdapter(edit=commit_edit)).conversation
    (store.repo_root / "notes.txt").write_text("local notes for review\n", encoding="utf-8")
    reviewer = FakeAdapter(response="REVISE\nMissing a case.")
    repo = {"repo_path": str(store.repo_root)}
    with patch.object(runner, "get_adapter", return_value=reviewer):
        first = mcp_call("trio_ask", task="review", prompt="Check error handling", targets=[target.conv_id, "notes.txt"], **repo)
        second = mcp_call("trio_ask", task="review", prompt="Check again", targets=["notes.txt", target.conv_id], **repo)
        reply = mcp_call("trio_reply", conv_id=second["conv_id"], message="Reconsider.", **repo)
    assert first["verdict"] == second["verdict"] == reply["verdict"] == "REVISE"
    assert reply["repo"] == repo["repo_path"]
    first_prompt = reviewer.calls[0]["prompt"]
    assert all(text in first_prompt for text in ("Check error handling", "+committed worker edit", "local notes for review"))
    assert reviewer.calls[-1]["session_id"] == "codex-session"
    assert reviewer.calls[-1]["sandbox"] == "read-only"
    assert store.get_conversation(reply["conv_id"]).mode == "review"


def test_in_place_dispatch_compares_run_boundaries(store):
    repo = store.repo_root
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("preexisting caller edit\n", encoding="utf-8")
    (repo / "old.txt").write_text("before\n", encoding="utf-8")
    (repo / "removed.txt").write_text("removed during turn\n", encoding="utf-8")

    def edit(cwd):
        old = cwd / "old.txt"
        info = old.stat()
        old.write_text("after!\n", encoding="utf-8")
        os.utime(old, ns=(info.st_atime_ns, info.st_mtime_ns))
        (cwd / "removed.txt").unlink()
        (cwd / "allowed.txt").write_text("allowed edit\n", encoding="utf-8")
        (cwd / "ignored.txt").write_text("ignored edit\n", encoding="utf-8")
        (cwd / ".trio" / "internal.txt").write_text("trio state\n", encoding="utf-8")

    conv = relay.dispatch_peer(
        store, prompt="Edit", use_worktree=False, adapter_override=FakeAdapter(edit=edit),
    ).conversation
    status = mcp_call("trio_status", conv_id=conv.conv_id, repo_path=str(repo), full=True)
    assert status["changed_paths"] == ["allowed.txt", "old.txt", "removed.txt"]


def test_in_place_overlap_warns_for_paths_that_do_not_exist(store, inline_worker):
    active = save_running(store, "wrk_active", pid=os.getpid())
    store.save_conversation(active)
    adapter = FakeAdapter()
    args = {"prompt": "Edit", "use_worktree": False, "adapter_override": adapter}
    overlapping = relay.dispatch_peer(store, **args).conversation
    separate = relay.dispatch_peer(store, **args).conversation
    with patch.object(runner, "get_adapter", return_value=adapter):
        repo = {"repo_path": str(store.repo_root), "prompt": "Edit"}
        unscoped = mcp_call("trio_dispatch", **repo, worktree=False)
        isolated = mcp_call("trio_dispatch", **repo)
    assert len(overlapping.warnings) == 1 and "wrk_active" in overlapping.warnings[0]
    assert "wrk_active" in unscoped["warnings"][0]
    assert "wrk_active" in separate.warnings[0] and "warnings" not in isolated
    assert unscoped["repo"] == isolated["repo"] == repo["repo_path"]


@pytest.mark.parametrize("harness", ["claude", "agy"])
def test_normal_dispatch_and_ask_keep_harness_settings(store, harness):
    if harness == "claude":
        module, adapter = claude, claude.ClaudeAdapter()
        binary = patch.object(module, "resolve_cli_command", side_effect=lambda name, args: ([name, *args], name))
        event = {"type": "result", "result": "done"}
    else:
        module, adapter = agy, agy.AgyAdapter()
        binary = patch.object(module, "find_agy_binary", return_value="agy")
        event = {"event": "result", "result": {"status": "SUCCESS", "response": "done"}}
    with (
        binary,
        patch.object(module, "run_cli_subprocess", return_value=ProcessResult(0, json.dumps(event), "", 0)) as run,
    ):
        direct = relay.dispatch_peer(store, prompt="Edit", to=harness, adapter_override=adapter)
        asked = relay.ask_peer(store, prompt="Read", to=harness, adapter_override=adapter)
    assert direct.turn.ok and asked.turn.ok
    for call, expected in zip(run.call_args_list, [Path(direct.conversation.cwd), Path(asked.conversation.cwd)], strict=True):
        assert call.kwargs["cwd"] == expected
        assert not {"--safe-mode", "--setting-sources", "--disable-slash-commands"} & set(call.kwargs["argv"])
        if harness == "agy" and call.kwargs["cwd"] == Path(asked.conversation.cwd):
            assert "--settings" in call.kwargs["argv"]
        else:
            assert "--settings" not in call.kwargs["argv"]


@pytest.mark.parametrize("command,expected", [
    (r"C:\Users\test\Python\python.exe -m pytest -q", [r"C:\Users\test\Python\python.exe", "-m", "pytest", "-q"]),
    (r'''"C:\Program Files\Python\python.exe" "D:\my repo\test.py" "" '' ''',
     [r"C:\Program Files\Python\python.exe", r"D:\my repo\test.py", "", ""]),
    (r"'C:\Program Files\Python\python.exe' 'D:\my repo\test.py'", [r"C:\Program Files\Python\python.exe", r"D:\my repo\test.py"]),
])
def test_acceptance_args_preserves_windows_paths(monkeypatch, command, expected):
    split = acceptance._split_command
    assert split(command, windows=True) == expected
    monkeypatch.setattr(acceptance, "_split_command", lambda cmd: split(cmd, windows=True))
    assert acceptance.acceptance_args(command) == expected
    assert acceptance.acceptance_args(expected) == expected


def test_acceptance_command_keeps_posix_splitting_and_rejects_empty_executable(monkeypatch):
    split = acceptance._split_command
    assert split(r'''python 'two words' escaped\ space ""''', windows=False) == ["python", "two words", "escaped space", ""]
    monkeypatch.setattr(acceptance, "_split_command", lambda cmd: split(cmd, windows=True))
    for command in ('"" arg', "'' arg"):
        with pytest.raises(ValueError, match="needs an executable"):
            acceptance.acceptance_args(command)


def test_host_acceptance_uses_worker_directory_and_captures_tail(store, tmp_path, detached_worker, monkeypatch):
    store.init_workspace()
    script = tmp_path / "accept.py"
    script.write_text(
        "import os, pathlib, sys\n"
        "assert 'committed worker edit' in pathlib.Path('tracked.txt').read_text()\n"
        "assert os.environ['TRIO_HOST_FIXTURE'] == 'host'\n"
        "for index in range(60): print(f'row {index}')\n"
        "print(pathlib.Path.cwd())\n"
        "sys.exit(7)\n",
        encoding="utf-8",
    )
    cmd = [sys.executable, str(script)]
    (store.trio_dir / "roles.toml").write_text(f"[acceptance]\ncmd = {json.dumps(cmd)}\n", encoding="utf-8")
    monkeypatch.setenv("TRIO_HOST_FIXTURE", "host")
    conv = relay.dispatch_peer(store, prompt="Edit then test", background=True).conversation
    assert worker.run_background_job(
        store.repo_root, conv.conv_id, detached_worker[conv.conv_id], adapter_override=FakeAdapter(edit=commit_edit),
    ) == 0
    status = mcp_call("trio_status", conv_id=conv.conv_id, repo_path=str(store.repo_root), full=True)
    acceptance = status["acceptance"]
    assert acceptance["cmd"] == cmd and acceptance["exit_code"] == 7
    assert status["status"] == "done" and status["error_code"] == "acceptance_failed"
    lines = acceptance["tail"].splitlines()
    assert len(lines) == 50 and lines[0] == "row 11" and lines[-1] == status["cwd"]
    overridden = relay.dispatch_peer(
        store, prompt="Skip configured command", accept_cmd=" ", adapter_override=FakeAdapter(),
    ).conversation
    assert overridden.acceptance is None


@pytest.mark.parametrize("role,cap", [("implementation", 4000), ("design", 6000)])
@pytest.mark.parametrize("excess", [0, 1])
def test_acceptance_failure_measures_full_worker_response(store, role, cap, excess):
    conv = save_running(store, "wrk_accepted")
    conv.role, conv.status = role, "done"
    conv.last_response = "x" * (cap + excess)
    conv.last_summary = conv.last_response[:300]
    conv.acceptance = AcceptanceResult(cmd="check", exit_code=2, tail="tests failed")
    delivery.surface_acceptance_failure(conv)
    store.save_conversation(conv)
    store.write_response(conv)
    status = mcp_call("trio_status", conv_id=conv.conv_id, repo_path=str(store.repo_root))
    assert status["summary"].startswith("ACCEPTANCE FAILED (exit 2). ")
    assert status["error_code"] == "acceptance_failed"
    if excess:
        assert status["truncated"] is True and status["response_chars"] == len(conv.last_response)
        assert status["response_path"] == str(store.response_path(conv.conv_id))
        assert len(status["summary"]) == 300
    else:
        assert not {"truncated", "response_chars", "response_path"} & status.keys()
    result = CliRunner().invoke(cli.app, ["wait", conv.conv_id, "--compact", "--repo", str(store.repo_root)])
    assert result.exit_code == 1 and json.loads(result.stdout) == {k: v for k, v in status.items() if k != "repo"}


def test_acceptance_failure_surfaces_and_clears_after_passing_reply(store, detached_worker, monkeypatch):
    command = [
        sys.executable, "-c", "import pathlib, sys; sys.exit(0 if pathlib.Path('passed').is_file() else 2)",
    ]
    cmd = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
    adapter = FakeAdapter(response="147 tests passed.", edit=commit_edit)
    monkeypatch.setattr(runner, "get_adapter", lambda harness: adapter)
    repo = {"repo_path": str(store.repo_root)}
    launched = mcp_call("trio_dispatch", **repo, prompt="Edit", accept_cmd=cmd)
    conv_id = launched["conv_id"]
    assert worker.run_background_job(store.repo_root, conv_id, detached_worker[conv_id], adapter) == 0
    result = mcp_call("trio_status", **repo, conv_id=conv_id)
    args = {**repo, "conv_id": result["conv_id"]}
    warning = f"Host acceptance failed (exit 2): {cmd}"
    prefix = "ACCEPTANCE FAILED (exit 2). "
    assert (result["status"], result["error_code"], result["error"]) == (
        "done", "acceptance_failed", warning,
    )
    assert result["warnings"] == [warning]
    status = mcp_call("trio_status", **args)
    assert status["summary"] == prefix + adapter.response
    full = mcp_call("trio_status", **args, full=True)
    assert full["last_response"] == adapter.response and full["resumable"]
    listing = mcp_call("trio_status", **repo)["conversations"]
    assert listing[0]["summary"] == prefix + adapter.response
    assert mcp_call("trio_reply", **args)["error_code"] == "invalid_argument"
    applied = mcp_call("trio_apply", **args)
    assert applied["status"] == "done" and applied["warnings"] == [warning] and applied["changed_paths"] == ["tracked.txt"]

    queued = mcp_call("trio_reply", **args, message="Fix acceptance")
    assert queued["status"] == "running"
    pending = mcp_call("trio_status", **args, full=True)
    assert not {"error", "error_code", "acceptance", "warnings"} & pending.keys()
    assert not pending["summary"].startswith(prefix)
    fixed = FakeAdapter(response="Fixed acceptance.", edit=lambda cwd: (cwd / "passed").touch())
    conv_id = args["conv_id"]
    assert worker.run_background_job(store.repo_root, conv_id, detached_worker[conv_id], fixed) == 0
    final = mcp_call("trio_status", **args, full=True)
    assert final["status"] == "done" and final["acceptance"]["exit_code"] == 0
    assert not {"error", "error_code", "warnings"} & final.keys()
    assert final["summary"] == fixed.response


@pytest.mark.parametrize("venv_name", [".venv", "venv"])
def test_acceptance_prepends_original_repo_venv(store, tmp_path, monkeypatch, venv_name):
    scripts_name, exe_suffix = ("Scripts", ".exe") if os.name == "nt" else ("bin", "")
    venv = store.repo_root / venv_name
    scripts = venv / scripts_name
    scripts.mkdir(parents=True)
    interpreter = scripts / f"python{exe_suffix}"
    if os.name == "nt":
        interpreter.touch()
    else:
        base_python = tmp_path / "base-python"
        base_python.touch(mode=0o755)
        interpreter.symlink_to(base_python)
    pytest_exe = scripts / f"pytest{exe_suffix}"
    pytest_exe.touch(mode=0o755)
    monkeypatch.setenv("PATH", os.pathsep.join(("", ".", os.environ["PATH"])))
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "other-venv"))

    def run(argv, cwd, env, output, timeout):
        assert cwd != store.repo_root and not (cwd / venv_name).exists()
        assert Path(argv[0]) == interpreter and argv[1:] == ["-m", "pytest"]
        assert env["VIRTUAL_ENV"] == str(venv)
        path_entries = env["PATH"].split(os.pathsep)
        assert Path(path_entries[0]) == scripts and all(Path(entry).is_absolute() for entry in path_entries)
        assert env["NoDefaultCurrentDirectoryInExePath"] == "1"
        pytest_argv, _ = acceptance._host_command(["pytest"], cwd, store.repo_root)
        assert Path(pytest_argv[0]) == pytest_exe
        return 0

    monkeypatch.setattr(acceptance, "_run_windows" if os.name == "nt" else "_run_posix", run)
    conv = relay.dispatch_peer(
        store, prompt="Test", accept_cmd=["python", "-m", "pytest"], adapter_override=FakeAdapter(),
    ).conversation
    assert conv.acceptance is not None and conv.acceptance.exit_code == 0


def test_acceptance_excludes_worker_executables_and_cleans_environment(store, monkeypatch):
    repo = store.repo_root
    name = Path(sys.executable).name
    (repo / name).write_bytes(b"this worker file must never be executed")
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", str(repo), str(Path(sys.executable).parent)]))
    monkeypatch.setenv("PYTHONPATH", str(repo))
    monkeypatch.setenv("NODE_OPTIONS", "fixture")
    monkeypatch.setenv("CLAUDECODE", "fixture")
    command = [name, "-c", (
        "import os; assert not {'PYTHONPATH', 'NODE_OPTIONS', 'CLAUDECODE'} & os.environ.keys(); "
        "print('host executable')"
    )]
    command = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
    # Git is unnecessary for this in-place turn. The only command on PATH is the host Python.
    result = relay.dispatch_peer(
        store, prompt="Host test", use_worktree=False, accept_cmd=command, adapter_override=FakeAdapter(),
    ).conversation
    assert result.acceptance is not None and result.acceptance.exit_code == 0, result.acceptance
    assert result.acceptance.tail.strip() == "host executable"


def test_reserved_paths_cannot_be_applied(store):
    def edit(cwd):
        (cwd / "pkg" / ".TrIo").mkdir(parents=True)
        (cwd / "pkg" / ".TrIo" / "roles.toml").write_text("worker-controlled\n", encoding="utf-8")
        (cwd / ".trio").mkdir(exist_ok=True)
        (cwd / ".trio" / "roles.toml").write_text("worker-controlled\n", encoding="utf-8")
        git(cwd, "add", "-f", ".trio/roles.toml", "pkg/.TrIo/roles.toml")

    conv = relay.dispatch_peer(store, prompt="Scoped", adapter_override=FakeAdapter(edit=edit)).conversation
    args = {"conv_id": conv.conv_id, "repo_path": str(store.repo_root)}
    status = mcp_call("trio_status", **args, full=True)
    reserved = [".trio/roles.toml", "pkg/.TrIo/roles.toml"]
    result = mcp_call("trio_apply", **args)
    assert result["status"] == "failed" and all(path in result["warnings"][0] for path in reserved)
    assert "changed_paths" not in result
    assert not (store.trio_dir / "roles.toml").exists()
    assert not (store.repo_root / "pkg").exists()


def test_patch_refuses_linked_ancestors(store, monkeypatch):
    repo = store.repo_root
    target = repo / "link"
    target.mkdir()
    actual_is_link = workspace.is_link
    monkeypatch.setattr(workspace, "is_link", lambda path: path == target or actual_is_link(path))
    assert workspace.forbidden_write_paths(repo, ["link/output.md"]) == ["link/output.md"]

    def edit(cwd):
        (cwd / "link").mkdir()
        (cwd / "link" / "output.md").write_text("inside worker\n", encoding="utf-8")

    conv = relay.dispatch_peer(store, prompt="Write", adapter_override=FakeAdapter(edit=edit)).conversation
    result = mcp_call("trio_apply", repo_path=str(repo), conv_id=conv.conv_id)
    assert result["status"] == "failed" and "link/output.md" in result["warnings"][0]
    assert not list(target.iterdir())


def test_apply_rolls_back_when_a_later_file_replacement_fails(store, monkeypatch):
    repo = store.repo_root
    (repo / "delete-me.bin").write_bytes(b"\x00before")
    git(repo, "add", "delete-me.bin")
    git(repo, "commit", "-m", "Add binary fixture")
    (repo / "untouched.bin").write_bytes(b"\x00independent")
    (repo / "tracked.txt").write_bytes(b"caller staged version\r\n")
    git(repo, "add", "tracked.txt")
    (repo / "tracked.txt").write_bytes(b"caller working version\r\n")

    def edit(cwd):
        (cwd / "delete-me.bin").unlink()
        (cwd / "added.txt").write_text("new file\n", encoding="utf-8")
        (cwd / "tracked.txt").write_text("worker edit\n", encoding="utf-8")
        (cwd / "zz-new-dir").mkdir()
        (cwd / "zz-new-dir" / "fail.txt").write_text("injected failure\n", encoding="utf-8")

    conv = relay.dispatch_peer(
        store, prompt="Multi-file patch", snapshot="working", adapter_override=FakeAdapter(edit=edit),
    ).conversation
    index = repo / ".git" / "index"
    before_index = index.read_bytes()
    before_tree = {path.name: path.read_bytes() for path in repo.iterdir() if path.is_file()}
    original_replace = workspace._replace_file

    def fail_last(target, data, mode, **kwargs):
        if target.name == "fail.txt":
            assert (repo / "added.txt").exists()
            assert (repo / "tracked.txt").read_bytes() != before_tree["tracked.txt"]
            assert not (repo / "delete-me.bin").exists()
            raise PermissionError("injected replacement failure")
        return original_replace(target, data, mode, **kwargs)

    monkeypatch.setattr(workspace, "_replace_file", fail_last)
    result = mcp_call("trio_apply", repo_path=str(repo), conv_id=conv.conv_id)
    assert result["status"] == "failed" and "changed_paths" not in result
    assert "injected replacement failure" in result["error"]
    assert {path.name: path.read_bytes() for path in repo.iterdir() if path.is_file()} == before_tree
    assert not (repo / "zz-new-dir").exists()
    assert index.read_bytes() == before_index


@pytest.mark.parametrize("save_during_fingerprint", [False, True])
def test_rollback_preserves_concurrent_saves_and_reports_conflicts(store, monkeypatch, save_during_fingerprint):
    repo = store.repo_root
    deleted = repo / "deleted.txt"
    deleted.write_bytes(b"original deletion target\n")
    git(repo, "add", "deleted.txt")
    git(repo, "commit", "-m", "Track deletion fixture")
    updates = {
        "added.txt": b"new file\n",
        "safe-to-undo.txt": b"only Trio wrote this\n",
        "tracked.txt": b"worker text\n",
        "z-fail.txt": b"later failure\n",
    }
    saved = {"added.txt": b"caller saved the new file\n", "tracked.txt": b"caller save\n"}

    def edit(cwd):
        for name, content in updates.items():
            (cwd / name).write_bytes(content)
        (cwd / deleted.name).unlink()

    original_replace = workspace._replace_file
    original_fingerprint = workspace.file_fingerprint
    save_on_read = False

    def fingerprint_then_save(path):
        nonlocal save_on_read
        fingerprint = original_fingerprint(path)
        if save_on_read and path == repo / "tracked.txt":
            save_on_read = False
            original = path.stat()
            pending = repo / "caller-save.tmp"
            pending.write_bytes(saved[path.name])
            os.utime(pending, ns=(original.st_atime_ns, original.st_mtime_ns))
            pending.replace(path)
        return fingerprint

    def save_then_fail(target, data, mode, **kwargs):
        nonlocal save_on_read
        if target.name == "z-fail.txt":
            assert not deleted.exists()
            deleted.write_bytes(b"caller recreated the deleted file\n")
            save_on_read = save_during_fingerprint
            raise PermissionError("injected later failure")
        written = original_replace(target, data, mode, **kwargs)
        if target.name in saved and not (target.name == "tracked.txt" and save_during_fingerprint):
            original = target.stat()
            target.write_bytes(saved[target.name])
            os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
        return written

    monkeypatch.setattr(workspace, "_replace_file", save_then_fail)
    monkeypatch.setattr(workspace, "file_fingerprint", fingerprint_then_save)
    conv = relay.dispatch_peer(store, prompt="Edit", adapter_override=FakeAdapter(edit=edit)).conversation
    result = mcp_call("trio_apply", repo_path=str(repo), conv_id=conv.conv_id)
    assert result["status"] == "failed"
    error = result["error"]
    assert deleted.read_bytes() == b"caller recreated the deleted file\n"
    assert "Rollback conflict at: added.txt, deleted.txt, tracked.txt" in error
    assert "injected later failure" in error
    assert all((repo / name).read_bytes() == content for name, content in saved.items())
    assert not (repo / "safe-to-undo.txt").exists()
    assert not (repo / "z-fail.txt").exists()


def test_acceptance_timeout_stops_descendants_before_publishing_completion(store, detached_worker):
    child = (
        "import time\n"
        "while True:\n"
        " with open('heartbeat', 'ab') as out: out.write(b'x')\n"
        " time.sleep(0.04)\n"
    )
    parent = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
        "time.sleep(30)\n"
    )
    conv = relay.dispatch_peer(
        store, prompt="Test timeout", background=True, timeout_sec=3, accept_cmd=[sys.executable, "-c", parent],
    ).conversation
    run = Thread(
        target=worker.run_background_job,
        args=(store.repo_root, conv.conv_id, detached_worker[conv.conv_id], FakeAdapter()),
    )
    run.start()
    try:
        beat = store.worktrees_dir / conv.conv_id / "heartbeat"
        deadline = time.monotonic() + 5
        while not beat.exists() and run.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert beat.is_file(), store.get_conversation(conv.conv_id).error
        assert store.get_conversation(conv.conv_id).status == "running"
        before = mcp_call("trio_apply", repo_path=str(store.repo_root), conv_id=conv.conv_id)
        assert before["status"] == "failed" and "running" in before["error"]
    finally:
        run.join(timeout=10)
    assert not run.is_alive()
    finished = store.get_conversation(conv.conv_id)
    assert finished.status == "done" and finished.acceptance.exit_code == 124
    assert finished.error_code == "acceptance_failed" and finished.last_summary.startswith("ACCEPTANCE FAILED (exit 124). ")
    assert finished.error in finished.warnings
    assert "timed out" in finished.acceptance.tail
    last = beat.read_bytes()
    time.sleep(0.2)
    assert beat.read_bytes() == last
    after = mcp_call("trio_apply", repo_path=str(store.repo_root), conv_id=conv.conv_id)
    assert after["status"] == "done" and after["changed_paths"] == ["heartbeat"]
    assert after["warnings"] == [finished.error]


def test_unconfirmed_acceptance_stops_patch_delivery(store, monkeypatch):
    def unconfirmed(*args):
        raise RuntimeError("Could not verify acceptance termination.")

    monkeypatch.setattr(delivery, "run_acceptance", unconfirmed)
    conv = relay.dispatch_peer(
        store, prompt="Change", accept_cmd=["python", "-m", "pytest"], adapter_override=FakeAdapter(edit=commit_edit),
    ).conversation
    assert conv.status == "failed" and conv.acceptance is None
    result = mcp_call("trio_apply", repo_path=str(store.repo_root), conv_id=conv.conv_id)
    assert result["status"] == "failed" and "no confirmed completion" in result["error"]


def test_mcp_dispatch_defaults_and_write_opt_out(store, inline_worker, monkeypatch):
    store.init_workspace()
    (store.trio_dir / "roles.toml").write_text(
        "[dispatch]\nallow_unsandboxed_write = true\n[dispatch.agy]\neffort = \"low\"\ntimeout_sec = 42\n",
        encoding="utf-8",
    )
    adapter = FakeAdapter("agy", response="long reply " * 80, edit=commit_edit)
    user_roles('[roles.implementation]\nbackend = "agy"')
    args = {"repo_path": str(store.repo_root), "prompt": "Build"}
    windows = SimpleNamespace(**{**vars(os), "name": "nt"})
    with patch.object(delivery, "os", windows), patch("trio_mcp.runner.get_adapter", return_value=adapter):
        dispatched = mcp_call("trio_dispatch", **args)
        assert dispatched["status"] == "done"
        assert (adapter.calls[0]["effort"], adapter.calls[0]["timeout_sec"]) == ("low", 42)
        (store.trio_dir / "roles.toml").write_text("[dispatch.agy]\nallow_unsandboxed_write = false\n", encoding="utf-8")
        assert mcp_call("trio_dispatch", **args)["error_code"] == "permission_denied"

    lookup = {"repo_path": str(store.repo_root), "conv_id": dispatched["conv_id"]}
    default = mcp_call("trio_status", **lookup)
    assert default["summary"] == adapter.response.strip() and default["changed_paths"] == ["tracked.txt"]
    assert "diff_stat" not in default
    full = mcp_call("trio_status", **lookup, full=True)
    assert full["last_response"] == adapter.response and "tracked.txt" in full["diff_stat"]


def test_resolve_cli_command_unwraps_npm_cmd_shim_on_windows(tmp_path, monkeypatch):
    node_exe = tmp_path / "node.exe"
    node_exe.write_text("", encoding="utf-8")
    js_entry = tmp_path / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    js_entry.parent.mkdir(parents=True)
    js_entry.write_text("// entry\n", encoding="utf-8")

    npm_cmd = tmp_path / "codex.CMD"
    npm_cmd.write_text(
        '@ECHO off\r\n"%_prog%"  "%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n',
        encoding="utf-8",
    )
    plain_cmd = tmp_path / "plain.cmd"
    plain_cmd.write_text("@echo off\r\necho plain %*\r\n", encoding="utf-8")

    monkeypatch.setattr("trio_mcp.adapters.process.os.name", "nt")
    monkeypatch.setattr(
        "trio_mcp.adapters.process.shutil.which",
        lambda name: str(npm_cmd) if name == "codex" else (str(plain_cmd) if name == "plain" else None),
    )

    argv, resolved = resolve_cli_command("codex", ["exec", "-"])
    assert argv == [str(node_exe), str(js_entry.resolve()), "exec", "-"]
    assert resolved == str(js_entry.resolve())

    plain_argv, plain_resolved = resolve_cli_command("plain", ["--flag"])
    assert plain_argv == ["cmd.exe", "/c", str(plain_cmd), "--flag"]
    assert plain_resolved == str(plain_cmd)


def test_gc_previews_and_reclaims_artifacts(store):
    def dispatch(edit=None):
        return relay.dispatch_peer(store, prompt="Build", adapter_override=FakeAdapter(edit=edit)).conversation

    def age(conv):
        conv.updated_at = "2000-01-01T00:00:00+00:00"
        store.save_conversation(conv)

    applied = dispatch(lambda cwd: (cwd / "delivered.txt").write_bytes(b"applied"))
    clean = dispatch()
    dirty = dispatch(commit_edit)
    young = dispatch()
    shared = dispatch()
    clean.last_response = "x" * 100_000
    for conv in (clean, dirty, shared):
        age(conv)

    queued = save_running(store, "conv_queued")
    queued.status = "queued"
    age(queued)
    active = save_running(store, "rev_active")
    active.mode = "review"
    active.cwd = shared.cwd
    age(active)

    repo = {"repo_path": str(store.repo_root)}
    delivery = mcp_call("trio_apply", conv_id=applied.conv_id, **repo)
    applied = store.get_conversation(applied.conv_id)
    assert delivery["status"] == "done" and applied.applied_at
    assert len(applied.applied_patch_hash) == 64
    assert Path(applied.cwd).is_dir() and (store.repo_root / "delivered.txt").read_bytes() == b"applied"

    temp_dirs = [store.tmp_dir / applied.conv_id, store.tmp_dir / "orphan"]
    scratch_dirs = [store.scratch_ctx_dir / clean.conv_id, store.scratch_ctx_dir / "agy_orphan"]
    retained = [
        store.tmp_dir / queued.conv_id,
        store.scratch_ctx_dir / f"agy_{active.conv_id}",
        store.scratch_ctx_dir / applied.conv_id,
        store.scratch_ctx_dir / f"agy_{applied.conv_id}",
    ]
    for directory in temp_dirs + scratch_dirs + retained:
        directory.mkdir(parents=True)
        (directory / "payload").write_bytes(b"payload")
    old_log = store.logs_dir / f"reply_{clean.conv_id}_t2.stdout.log"
    old_log.write_bytes(b"log")
    retained_log = store.logs_dir / f"{clean.conv_id}-{queued.conv_id}.stderr.log"
    retained_log.write_bytes(b"live log")
    young_log = store.logs_dir / f"dispatch_{young.conv_id}.stdout.log"
    young_log.touch()
    store.write_response(clean)
    store.write_response(queued)
    old_responses = [store.response_path(conv.conv_id) for conv in (clean, dirty, shared)]
    removed = [Path(applied.cwd), Path(clean.cwd), old_log, *old_responses, *temp_dirs, *scratch_dirs]
    retained.extend([Path(dirty.cwd), Path(young.cwd), Path(shared.cwd), retained_log, young_log, store.response_path(queued.conv_id)])

    stale = store.worktrees_dir / "stale-registration"
    git(store.repo_root, "worktree", "add", "--detach", str(stale))
    shutil.rmtree(stale)
    git_before = git(store.repo_root, "worktree", "list", "--porcelain").stdout
    db_before = store.db_path.read_bytes()
    objects = store.repo_root / ".git" / "objects"
    objects_before = set(objects.rglob("*"))

    preview = housekeeping.collect_garbage(store.repo_root, prune_db=True)
    categories = preview["categories"]
    assert preview["ok"] and preview["dry_run"]
    assert categories["worktrees"]["count"] == 2 and categories["worktrees"]["bytes"] > 0
    assert categories["unapplied_changes"]["items"] == [f".trio/worktrees/{dirty.conv_id}"]
    assert categories["tmp"]["bytes"] == categories["scratch_ctx"]["bytes"] == 14
    assert categories["scratch_ctx"]["items"] == sorted(path.relative_to(store.repo_root).as_posix() for path in scratch_dirs)
    assert categories["logs"]["bytes"] == 3
    assert categories["responses"]["items"] == sorted(path.relative_to(store.repo_root).as_posix() for path in old_responses)
    assert categories["responses"]["bytes"] == 100_000 + len(dirty.last_response) + len(shared.last_response)
    assert not categories["database"]["count"]  # The active log also names the old conversation.
    assert preview["total"]["count"] == 10
    assert all(path.exists() for path in removed + retained)
    assert store.db_path.read_bytes() == db_before and set(objects.rglob("*")) == objects_before
    assert git(store.repo_root, "worktree", "list", "--porcelain").stdout == git_before

    collected = CliRunner().invoke(cli.app, ["gc", "--repo", str(store.repo_root), "--apply", "--json"])
    assert collected.exit_code == 0, collected.output
    result = json.loads(collected.stdout)
    assert result["total"] == preview["total"] and not result["dry_run"]
    assert not any(path.exists() for path in removed)
    assert all(path.exists() for path in retained)
    assert store.get_conversation(clean.conv_id).cleaned
    for conv in (applied, clean):
        assert git(store.repo_root, "branch", "--list", conv.branch_name).stdout == ""
    assert "stale-registration" not in git(store.repo_root, "worktree", "list", "--porcelain").stdout

    retained_log.unlink()
    preview = housekeeping.collect_garbage(store.repo_root, include_unapplied=True, prune_db=True)
    assert preview["categories"]["database"]["items"] == sorted([clean.conv_id, dirty.conv_id])
    result = housekeeping.collect_garbage(store.repo_root, apply=True, include_unapplied=True, prune_db=True)
    assert result["ok"] and result["categories"]["unapplied_changes"]["count"] == 1
    assert result["categories"]["database"]["count"] == 2 and result["categories"]["database"]["bytes"] > 0
    for conv in (clean, dirty):
        with pytest.raises(KeyError):
            store.get_conversation(conv.conv_id)
    assert not Path(dirty.cwd).exists() and Path(shared.cwd).is_dir()


def test_light_gc_only_reclaims_terminal_tmp_and_unchanged_old_applied_worktrees(store):
    def create(name, *, applied=True, age=True):
        conv = relay.dispatch_peer(store, prompt="Build", adapter_override=FakeAdapter(
            edit=lambda cwd: (cwd / name).write_text("worker output", encoding="utf-8"),
        )).conversation
        if applied:
            assert relay.apply_worktree(store, conv.conv_id)["ok"]
            conv = store.get_conversation(conv.conv_id)
            if age:
                conv.applied_at = "2000-01-01T00:00:00+00:00"
                store.save_conversation(conv)
        return conv

    reclaim = create("applied.txt")
    modified = create("modified.txt")
    (Path(modified.cwd) / "modified.txt").write_text("more edits", encoding="utf-8")
    young = create("young.txt", age=False)
    unapplied = create("unapplied.txt", applied=False)
    ignored = create("with-output.txt")
    (store.repo_root / ".git/info/exclude").write_text("output.bin\n", encoding="utf-8")
    (Path(ignored.cwd) / "output.bin").write_bytes(b"uncopied output")
    active = save_running(store, "wrk_gc_active", pid=os.getpid())
    tmp = store.tmp_dir / active.conv_id
    terminal_tmp = store.tmp_dir / reclaim.conv_id
    for directory in (tmp, terminal_tmp):
        directory.mkdir(parents=True)
    log = store.logs_dir / f"{reclaim.conv_id}.stdout.log"
    log.write_text("keep this log", encoding="utf-8")

    housekeeping.collect_light_garbage(store.repo_root)

    assert not terminal_tmp.exists() and tmp.exists() and log.exists()
    assert store.response_path(reclaim.conv_id).exists()
    assert store.get_conversation(reclaim.conv_id).remote_session_id == reclaim.remote_session_id
    assert not Path(reclaim.cwd).exists() and store.get_conversation(reclaim.conv_id).cleaned
    assert not git(store.repo_root, "branch", "--list", reclaim.branch_name).stdout
    assert all(Path(conv.cwd).exists() for conv in (modified, young, unapplied, ignored))


def test_gc_protects_edits_made_after_apply_and_caps_preview(store):
    conv = relay.dispatch_peer(store, prompt="Build", adapter_override=FakeAdapter(
        edit=lambda cwd: (cwd / "delivered.txt").write_bytes(b"applied"),
    )).conversation
    assert relay.apply_worktree(store, conv.conv_id)["ok"]
    (Path(conv.cwd) / "delivered.txt").write_bytes(b"changed since apply")
    for i in range(35):
        (store.tmp_dir / f"orphan-{i:02}").mkdir(parents=True)
    preview = housekeeping.collect_garbage(store.repo_root, older_than_days=0)
    assert preview["categories"]["worktrees"]["count"] == 0
    assert preview["categories"]["unapplied_changes"]["count"] == 1
    temp = preview["categories"]["tmp"]
    assert (temp["count"], len(temp["items"]), temp["omitted"]) == (35, 30, 5)


def test_mcp_caps_path_and_warning_output_without_changing_stored_data(store, inline_worker):
    paths = [f"path-{i:02}.txt" for i in range(35)]

    def edit(cwd):
        for path in paths:
            (cwd / path).touch()

    repo = {"repo_path": str(store.repo_root)}
    with patch.object(runner, "get_adapter", return_value=FakeAdapter(edit=edit)):
        dispatched = mcp_call("trio_dispatch", **repo, prompt="Build")
        conv_id = dispatched["conv_id"]
        replied = mcp_call("trio_reply", **repo, conv_id=conv_id, message="Continue")
    conv = store.get_conversation(conv_id)
    assert conv.changed_paths == paths
    conv.warnings = [f"Warning {i}" for i in range(35)]
    store.save_conversation(conv)
    status = mcp_call("trio_status", **repo, conv_id=conv_id)
    for result in (dispatched, replied, status):
        assert result["changed_paths"] == paths[:30] and result["changed_paths_total"] == 35
    listed = mcp_call("trio_status", **repo)["conversations"][0]
    assert "warnings" not in listed
    assert status["warnings"] == conv.warnings[:5]
    full = mcp_call("trio_status", **repo, conv_id=conv_id, full=True)
    assert full["warnings"] == conv.warnings and full["changed_paths"] == paths[:30]
    assert full["changed_paths_total"] == 35


def test_subdirectory_shares_repository_state_and_transaction_lock(store, inline_worker):
    subdir = store.repo_root / "pkg"
    subdir.mkdir()
    nested = TrioStore(subdir)
    assert nested.repo_root == store.repo_root and nested.db_path == store.db_path
    with patch.object(runner, "get_adapter", return_value=FakeAdapter()):
        result = mcp_call("trio_ask", task="technical", prompt="Check", repo_path=str(subdir))
    assert result["repo"] == str(store.repo_root)
    assert store.get_conversation(result["conv_id"]).status == "done"
    assert not (subdir / ".trio").exists()

    entered, acquired = Event(), Event()

    def take_lock():
        entered.set()
        with nested.write_transaction():
            acquired.set()

    with store.write_transaction():
        thread = Thread(target=take_lock)
        thread.start()
        assert entered.wait(2)
        assert not acquired.wait(0.1)
    thread.join(5)
    assert not thread.is_alive() and acquired.is_set()


@pytest.mark.parametrize("explicit", [False, True])
def test_non_git_root_requires_explicit_path_or_default(tmp_path, monkeypatch, inline_worker, explicit):
    monkeypatch.chdir(tmp_path)
    environment = workspace.git_environment
    monkeypatch.setattr(workspace, "git_environment", lambda *args, **kwargs: dict(
        environment(*args, **kwargs), GIT_CEILING_DIRECTORIES=str(tmp_path.parent),
    ))
    with patch.object(mcp_server, "_host_repo", return_value=None):
        if explicit:
            with patch.object(runner, "get_adapter", return_value=FakeAdapter()):
                result = mcp_call("trio_ask", task="technical", prompt="Check", repo_path=str(tmp_path))
            assert result["status"] == "done" and result["repo"] == str(tmp_path)
        else:
            with pytest.raises(ValueError, match="repo_path explicitly or set TRIO_DEFAULT_REPO"):
                mcp_server._resolve_repo(".", None)
            result = mcp_call("trio_status")
            assert result["error_code"] == "invalid_argument" and not (tmp_path / ".trio").exists()
    with patch.object(workspace, "find_git_root", side_effect=None, return_value=None):
        assert TrioStore(tmp_path).repo_root == tmp_path.resolve()


def test_stream_logs_are_visible_before_process_exit(store):
    conv = save_running(store, "wrk_stream")
    conv.run_id = "stream_live"
    store.save_conversation(conv)
    release = store.repo_root / "release"
    code = (
        "import json, pathlib, sys, time\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Working on tracked.txt'}}), flush=True)\n"
        "print('Live stderr diagnostic', file=sys.stderr, flush=True)\n"
        "deadline = time.monotonic() + 10\n"
        "while not pathlib.Path(sys.argv[1]).exists() and time.monotonic() < deadline: time.sleep(0.01)\n"
    )
    results = []
    thread = Thread(target=lambda: results.append(run_cli_subprocess(
        argv=[sys.executable, "-c", code, str(release)], cwd=store.repo_root,
        logs_dir=store.logs_dir, run_id=conv.run_id, timeout_sec=15,
    )))
    (store.logs_dir / f"{conv.run_id}.worker.log").write_text("Worker started\n", encoding="utf-8")
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            tail = runner.read_log_tail(store, conv, 20)
            if "Working on tracked.txt" in tail and "Live stderr diagnostic" in tail:
                break
            time.sleep(0.01)
        assert thread.is_alive()
        assert all(message in tail for message in ("Worker started", "Working on tracked.txt", "Live stderr diagnostic"))
        assert '"item"' not in tail
        status = mcp_call("trio_status", conv_id=conv.conv_id, full=True, repo_path=str(store.repo_root))
        assert "Working on tracked.txt" in status["log_tail"] and status["cancel_cmd"]
    finally:
        release.touch()
        thread.join(10)
    assert not thread.is_alive() and results[0].returncode == 0
    assert "Working on tracked.txt" in results[0].stdout_log.read_text(encoding="utf-8")
    assert results[0].stderr == results[0].stderr_log.read_bytes().decode("utf-8")


def test_git_timeout_is_enforced(store):
    with patch.object(workspace.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 0.25)) as run:
        with pytest.raises(RuntimeError, match="Git status timed out after 0.25s"):
            workspace.git_run(store.repo_root, "status", timeout_sec=0.25)
    assert run.call_args.kwargs["timeout"] == 0.25
    with patch.object(workspace.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=b"", stderr=b"")) as run:
        workspace.git_run(store.repo_root, "status")
    assert run.call_args.kwargs["timeout"] == 120


def test_background_worktree_and_snapshot_are_prepared_in_worker(store, detached_worker):
    with patch.object(delivery, "_create_isolated_worktree", side_effect=AssertionError("preparation in launcher")):
        conv = relay.dispatch_peer(store, prompt="Edit", background=True, snapshot="working").conversation
    assert conv.status == "queued" and conv.worktree_path is None and conv.base_sha is None
    assert "preparation" in conv.last_summary and not (store.worktrees_dir / conv.conv_id).exists()
    head = git(store.repo_root, "rev-parse", "HEAD").stdout.strip()
    (store.repo_root / "tracked.txt").write_text("Changed after queueing\n", encoding="utf-8")
    adapter = FakeAdapter(edit=lambda cwd: (
        (cwd / "tracked.txt").read_text(encoding="utf-8") == "Changed after queueing\n"
    ) or pytest.fail("snapshot did not use preparation-time state"))
    create = delivery._create_isolated_worktree

    def prepare(preparing_store, *args):
        assert preparing_store._transaction.get() is None
        assert preparing_store._worktree_locked.get()
        assert preparing_store.get_conversation(conv.conv_id).status == "queued"
        return create(preparing_store, *args)

    with patch.object(delivery, "_create_isolated_worktree", side_effect=prepare):
        assert worker.run_background_job(store.repo_root, conv.conv_id, detached_worker[conv.conv_id], adapter) == 0
    final = store.get_conversation(conv.conv_id)
    assert final.status == "done" and final.cwd == final.worktree_path and final.branch_name == f"trio/{conv.conv_id}"
    assert final.base_sha == head and final.snapshot_sha != head and len(final.snapshot_overlay_hash) == 64
    assert final.snapshot_skipped_paths == [] and final.changed_paths == []


@pytest.mark.parametrize("partial", [False, True])
def test_cancel_queued_dispatch_removes_partial_worktree_and_branch(store, detached_worker, partial):
    conv = relay.dispatch_peer(store, prompt="Edit", background=True, snapshot="working").conversation
    if partial:
        delivery._create_isolated_worktree(store, conv.conv_id, "head", 0)
    with patch.object(runner, "_terminate_process_by_pid") as terminate:
        cancelled = runner.cancel_conversation(store, conv.conv_id)
    terminate.assert_called_once_with(conv.pid)
    assert cancelled.error_code == "cancelled" and not cancelled.resumable
    assert not (store.worktrees_dir / conv.conv_id).exists()
    assert git(store.repo_root, "show-ref", "--verify", f"refs/heads/trio/{conv.conv_id}", check=False).returncode
    adapter = FakeAdapter()
    assert worker.run_background_job(store.repo_root, conv.conv_id, detached_worker[conv.conv_id], adapter) == 1
    assert not adapter.calls and store.get_conversation(conv.conv_id).error_code == "cancelled"


def test_cancel_stops_queued_worker_while_preparation_holds_worktree_lock(store, monkeypatch):
    helper = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from trio_mcp import delivery, worker\n"
        "create = delivery._create_isolated_worktree\n"
        "def prepare(*args):\n"
        " result = create(*args)\n"
        " (Path(sys.argv[1]) / 'prep.started').touch()\n"
        " time.sleep(60)\n"
        " return result\n"
        "delivery._create_isolated_worktree = prepare\n"
        "raise SystemExit(worker.main(sys.argv[1:]))\n"
    )
    real_popen = subprocess.Popen
    processes = []

    def launch(argv, **kwargs):
        process = real_popen([sys.executable, "-c", helper, *argv[-3:]], **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(runner, "subprocess", SimpleNamespace(**{**vars(subprocess), "Popen": launch}))
    conv = relay.dispatch_peer(store, prompt="Prepare", background=True).conversation
    try:
        marker = store.repo_root / "prep.started"
        deadline = time.monotonic() + 8
        while not marker.exists() and time.monotonic() < deadline and processes[0].poll() is None:
            time.sleep(0.02)
        assert marker.exists(), runner.read_log_tail(store, conv, 20)
        assert store.get_conversation(conv.conv_id).status == "queued"
        started = time.monotonic()
        cancelled = runner.cancel_conversation(store, conv.conv_id)
        assert time.monotonic() - started < 10
        assert cancelled.error_code == "cancelled" and not runner.is_pid_alive(conv.pid)
        assert not (store.worktrees_dir / conv.conv_id).exists()
        assert git(store.repo_root, "show-ref", "--verify", f"refs/heads/trio/{conv.conv_id}", check=False).returncode
    finally:
        if processes[0].poll() is None:
            runner._terminate_process_by_pid(processes[0].pid)
        processes[0].wait(timeout=5)


@pytest.mark.parametrize("event_type", ["turn.failed", "error"])
@pytest.mark.parametrize("message", [None, "upstream failed"])
def test_codex_fatal_event_overrides_zero_exit_and_intermediate_output(store, event_type, message):
    events = [
        {"type": "thread.started", "thread_id": "saved"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Let me investigate"}},
        {"type": event_type, "error": {"message": message}} if message else {"type": event_type},
    ]
    with (
        patch.object(codex, "resolve_cli_command", return_value=(["codex"], "codex")),
        patch.object(codex, "run_cli_subprocess", return_value=ProcessResult(0, "\n".join(map(json.dumps, events)), "", 0)),
    ):
        turn = codex.CodexAdapter().run_turn(prompt="Check", cwd=store.repo_root, logs_dir=store.logs_dir, run_id="fatal")
    assert not turn.ok and event_type in turn.raw_error and turn.returncode == 0
    assert turn.session_id == "saved" and turn.response_text == "Let me investigate"
    if message:
        assert message in turn.raw_error


@pytest.mark.parametrize("target", ["claude", "codex"])
@pytest.mark.parametrize("failure", ["missing", "remove", "add", "timeout"])
def test_setup_mcp_failure_exits_nonzero_and_restores_existing_config(isolated_home, monkeypatch, target, failure):
    monkeypatch.setenv("CODEX_HOME", str(isolated_home / ".codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(isolated_home))
    path = isolated_home / ".claude.json" if target == "claude" else isolated_home / ".codex/config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    original = (b'{"mcpServers":{"trio":{"command":"old","args":["mcp"],"env":{"KEEP":"yes"}}},"other":42}\n'
                if target == "claude" else b'# Preserve comments\n[mcp_servers.trio]\ncommand = "old"\nargs = ["mcp"]\n')
    path.write_bytes(original)
    calls = []

    def run(argv, **kwargs):
        operation = argv[2]
        calls.append(operation)
        path.write_bytes(b"partially changed config")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 30)
        return SimpleNamespace(returncode=int(operation == failure), stdout="", stderr="registration failed")

    with (
        patch.object(cli, "_resolve_trio_executable", return_value="trio"),
        patch.object(cli, "resolve_cli_command", side_effect=lambda binary, args: ([], None) if failure == "missing" else ([binary, *args], binary)),
        patch.object(cli.subprocess, "run", side_effect=run),
    ):
        result = CliRunner().invoke(cli.app, ["setup-mcp", "--target", target, "--apply"])
    assert result.exit_code == 1 and "FAILED" in result.output and "restored" in result.output
    assert path.read_bytes() == original
    assert calls == ([] if failure == "missing" else ["remove", "add"] if failure == "add" else ["remove"])


def simulate_mcp_registration(argv, *, fails=False, **kwargs):
    if not fails and argv[:3] == ["codex", "mcp", "add"]:
        path = Path(os.environ["CODEX_HOME"]) / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('[mcp_servers.trio]\ncommand = "trio"\nargs = ["mcp"]\n', encoding="utf-8")
    return SimpleNamespace(returncode=int(fails), stdout="", stderr="registration failed")


def test_setup_mcp_all_reports_partial_failure_and_continues(isolated_home, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(isolated_home / ".codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(isolated_home))
    with (
        patch.object(cli, "_resolve_trio_executable", return_value="trio"),
        patch.object(cli, "resolve_cli_command", side_effect=lambda binary, args: ([binary, *args], binary)),
        patch.object(cli.subprocess, "run", side_effect=lambda argv, **kwargs: simulate_mcp_registration(
            argv, fails=argv[0] == "claude",
        )),
    ):
        result = CliRunner().invoke(cli.app, ["setup-mcp", "--apply"])
    assert result.exit_code == 1 and "FAILED" in result.output
    assert "codex registered" in result.output and "antigravity registered" in result.output
    config = tomllib.loads((isolated_home / ".codex/config.toml").read_text(encoding="utf-8"))
    assert config["mcp_servers"]["trio"]["tool_timeout_sec"] == 360


def test_codex_registration_only_changes_stdio_values():
    original = (
        '# preamble\r\n[mcp_servers."trio.dev"]  # active\r\n'
        "  command  =  'old#bin'  # keep command comment\r\n"
        'args=["#old"] # keep args [brackets]\r\n'
        'tool_timeout_sec = 210 # custom\r\nenabled = false\r\n'
        '[mcp_servers."trio.dev".env]\r\ncommand = "env override"\r\n'
        '[mcp_servers.other]\r\ncommand = "other"\r\nargs = []'
    )
    exe, args = r"C:\program files\custom #1\trio.exe", ['mcp', 'a "quote"']
    result = cli._codex_registration(original, "trio.dev", exe, args)
    assert result == original.replace("'old#bin'", json.dumps(exe)).replace('["#old"]', json.dumps(args))
    assert cli._codex_registration(result, "trio.dev", exe, args) == result


@pytest.mark.parametrize("timeout", [None, 415])
def test_codex_new_registration_defaults_timeout_without_overriding_cli_value(isolated_home, monkeypatch, timeout):
    monkeypatch.setenv("CODEX_HOME", str(isolated_home))
    path = isolated_home / "config.toml"
    path.write_text('model = "custom"\n', encoding="utf-8")

    def register(argv, **kwargs):
        assert argv[1:4] == ["mcp", "add", "trio"]
        with path.open("a", encoding="utf-8") as file:
            file.write('[mcp_servers.trio]\ncommand = "trio"\nargs = ["mcp"]\n')
            if timeout is not None:
                file.write(f"tool_timeout_sec = {timeout}\n")
            file.write('[mcp_servers.trio.env]\nKEEP = "yes"\n')
        return SimpleNamespace(returncode=0)

    with (
        patch.object(cli, "resolve_cli_command", side_effect=lambda name, args: ([name, *args], name)),
        patch.object(cli.subprocess, "run", side_effect=register),
    ):
        cli._register_mcp_cli("codex", "trio", "trio", ["mcp"])
    doc = tomllib.loads(path.read_text(encoding="utf-8"))
    assert doc["model"] == "custom"
    assert doc["mcp_servers"]["trio"] == {
        "command": "trio", "args": ["mcp"], "tool_timeout_sec": timeout or 360, "env": {"KEEP": "yes"},
    }


@pytest.mark.parametrize("original", [
    'mcp_servers.trio = { command = "old", args = ["mcp"] }\n',
    '[mcp_servers.trio]\ncommand = "old"\nargs = [\n  "mcp", # preserve\n]\n',
    '[mcp_servers.trio]\nurl = "https://example.invalid"\n',
    '[mcp_servers.trio]\ncommand = "old"\n"args" = ["mcp"]\n',
])
def test_codex_registration_rejects_unsupported_layout_before_mutating(isolated_home, monkeypatch, original):
    monkeypatch.setenv("CODEX_HOME", str(isolated_home))
    path = isolated_home / "config.toml"
    path.write_bytes(original.encode())
    with patch.object(cli.subprocess, "run") as run, patch.object(Path, "write_bytes") as write:
        with pytest.raises(ValueError, match="Unsupported Codex layout"):
            cli._register_mcp_cli("codex", "trio", "trio", ["mcp"])
    run.assert_not_called()
    write.assert_not_called()
    assert path.read_bytes() == original.encode()


@pytest.mark.parametrize("target", ["antigravity", "claude", "codex"])
def test_setup_mcp_preserves_custom_server_settings(isolated_home, monkeypatch, target):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(isolated_home))
    monkeypatch.setenv("CODEX_HOME", str(isolated_home / ".codex"))
    path = isolated_home / {
        "antigravity": ".gemini/config/mcp_config.json", "codex": ".codex/config.toml", "claude": ".claude.json",
    }[target]
    path.parent.mkdir(parents=True, exist_ok=True)
    if target == "codex":
        path.write_text(
            '# keep comment\nother = 12\n[mcp_servers.trio]\ncommand = "old"\nargs = ["old"]\n'
            'tool_timeout_sec = 415\nenabled = false\n[mcp_servers.trio.env]\nKEEP = "yes"\n', encoding="utf-8",
        )
    else:
        path.write_text(json.dumps({"other": 12, "mcpServers": {"trio": {
            "command": "old", "args": ["old"], "env": {"KEEP": "yes"}, "timeoutSeconds": 42, "enabled": False,
        }}}), encoding="utf-8")

    def register(argv, **kwargs):
        added = argv[2] == "add"
        if target == "codex":
            text = 'other = 12\n' + ('[mcp_servers.trio]\ncommand = "new"\nargs = ["mcp"]\n' if added else "")
        else:
            text = json.dumps({"other": 12, "mcpServers": {"trio": {"command": "new", "env": {}}} if added else {}})
        path.write_text(text, encoding="utf-8")
        return SimpleNamespace(returncode=0)

    with (
        patch.object(cli, "_resolve_trio_executable", return_value="new"),
        patch.object(cli, "resolve_cli_command", side_effect=lambda name, args: ([name, *args], name)),
        patch.object(cli.subprocess, "run", side_effect=register),
    ):
        result = CliRunner().invoke(cli.app, ["setup-mcp", "--target", target, "--apply"])
    assert result.exit_code == 0, result.output
    text = path.read_text(encoding="utf-8")
    data = tomllib.loads(text) if target == "codex" else json.loads(text)
    entry = data["mcp_servers" if target == "codex" else "mcpServers"]["trio"]
    assert data["other"] == 12 and entry["command"] == "new" and entry["args"] == ["mcp"]
    assert entry["env"] == {"KEEP": "yes"} and entry["enabled"] is False
    if target == "codex":
        assert entry["tool_timeout_sec"] == 415 and "# keep comment" in text
    else:
        assert entry["timeoutSeconds"] == (360 if target == "antigravity" else 42)


def test_agy_health_accepts_claude_only_and_reports_model_timeout():
    with (
        patch.object(agy, "find_agy_binary", return_value="agy"),
        patch.object(agy, "run_cli_subprocess", side_effect=[
            ProcessResult(0, "v1\n", "", 0), ProcessResult(0, "claude-opus-5-5-high\tOpus\n", "", 0),
            ProcessResult(0, "v1\n", "", 0), ProcessResult(-1, "", "", 25, timed_out=True),
        ]),
    ):
        healthy = agy.AgyAdapter().health_check()
        assert healthy.authenticated and healthy.version == "v1"
        timeout = agy.AgyAdapter().health_check()
        assert not timeout.authenticated and "timed out" in timeout.auth_detail


@pytest.mark.parametrize("case,resumable,retryable", [
    ("done", True, False), ("failed", True, True), ("timeout", True, True),
    ("empty", True, True), ("no_prompt", True, False), ("cleaned", False, False),
    ("missing_cwd", False, False), ("cancelled", False, True),
    ("in_place", True, False), ("host_limit", True, True),
])
def test_terminal_result_flags_match_read_only_retry_contract(store, case, resumable, retryable):
    conv = save_running(store, "conv_flags")
    conv.mode, conv.status = "ask", "failed"
    conv.original_prompt, conv.remote_session_id = "Check", "session"
    conv.last_response = "Response"
    if case in {"done", "timeout"}:
        conv.status = case
    elif case == "empty":
        conv.status, conv.last_response = "done", ""
    elif case == "no_prompt":
        conv.original_prompt = None
    elif case == "cleaned":
        conv.cleaned = True
    elif case == "missing_cwd":
        conv.cwd = str(store.repo_root / "missing")
    elif case == "cancelled":
        conv.error_code = "cancelled"
    elif case in {"in_place", "host_limit"}:
        conv.mode, conv.diff_status = "dispatch", "clean"
        if case == "host_limit":
            conv.error_code = "host_limit"
    store.save_conversation(conv)
    before = store.db_path.read_bytes()
    for full in (False, True):
        status = mcp_call("trio_status", conv_id=conv.conv_id, full=full, repo_path=str(store.repo_root))
        assert status.get("resumable", False) is (resumable and (full or case != "done"))
        assert status.get("retryable", False) is retryable
        assert all(status[key] is True for key in ("resumable", "retryable") if key in status)
    assert relay.retry_eligible(TrioStore(store.repo_root, read_only=True), conv) is retryable
    assert store.db_path.read_bytes() == before
    if retryable:
        assert relay.retry_peer(store, conv_id=conv.conv_id, background=False, adapter_override=FakeAdapter()).conversation.status == "done"
    else:
        with pytest.raises((ValueError, RuntimeError)):
            relay.retry_peer(store, conv_id=conv.conv_id, background=False, adapter_override=FakeAdapter())


@pytest.mark.parametrize("role,mode,harness,reason", [
    ("second_opinion", "ask", "agy", "disabled"),
    ("design", "dispatch", "agy", "allow_design_doc"),
])
def test_status_and_reply_agree_on_current_policy(store, role, mode, harness, reason):
    if role == "second_opinion":
        user_roles("[roles.second_opinion]\nenabled = false\n")
    conv = save_running(store, "conv_policy")
    conv.role, conv.mode, conv.harness = role, mode, harness
    conv.remote_session_id = "saved-session"
    conv.status, conv.original_prompt = "failed", "First turn"
    if mode == "dispatch":
        conv.design_doc = "plan.md"
    store.save_conversation(conv)
    args = {"conv_id": conv.conv_id, "repo_path": str(store.repo_root)}
    before = store.db_path.read_bytes()
    for full in (False, True):
        status = mcp_call("trio_status", full=full, **args)
        assert not {"resumable", "retryable"} & status.keys()
    for command in (["status", conv.conv_id], ["wait", conv.conv_id, "--json"]):
        result = CliRunner().invoke(cli.app, [*command, "--repo", str(store.repo_root)])
        assert json.loads(result.stdout)["resumable"] is False
    assert store.db_path.read_bytes() == before
    assert not relay.reply_eligible(store, conv)
    with pytest.raises(ValueError, match=reason):
        relay.reply_peer(store, conv_id=conv.conv_id, message="Continue", adapter_override=FakeAdapter(harness))
    if role == "second_opinion":
        user_roles("[roles.second_opinion]\nenabled = true\n")
        assert mcp_call("trio_status", full=True, **args)["resumable"] is True


def test_full_status_uses_curated_business_fields(store):
    conv = relay.ask_peer(store, prompt="Check", adapter_override=FakeAdapter()).conversation
    status = mcp_call("trio_status", conv_id=conv.conv_id, repo_path=str(store.repo_root), full=True)
    assert set(status) == {
        "repo", "conv_id", "status", "harness", "mode", "cwd", "turn_count", "summary",
        "last_response", "resumable", "response_path", "updated_at", "role", "timeout_sec",
    }
    assert all(value not in (None, [], "", False) for value in status.values())


def test_command_quoting_handles_executable_spaces_and_literal_arguments(tmp_path):
    arguments = ["path with spaces", "dollar$sign", "quote'and\"double", "amp&ersand", "tick`mark"]
    if os.name == "nt":
        script = tmp_path / "helper with spaces.ps1"
        script.write_text("ConvertTo-Json -Compress -InputObject @($args)\n", encoding="utf-8")
        command = formatting._command_str([str(script), *arguments])
        assert command.startswith("& '")
        argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command]
    else:
        script = tmp_path / "helper with spaces"
        script.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
        script.chmod(0o700)
        command = formatting._command_str([str(script), *arguments])
        assert not command.startswith("&")
        argv = ["sh", "-c", command]
    result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", timeout=10, creationflags=CREATE_NO_WINDOW)
    assert result.returncode == 0, result.stderr
    assert (json.loads(result.stdout) if os.name == "nt" else result.stdout.splitlines()) == arguments


def test_cancel_command_runs_in_declared_shell(store, detached_worker):
    conv = relay.dispatch_peer(store, prompt="Queued", background=True).conversation
    # This fixture has no actual worker; avoid terminating the test process in the CLI.
    with store._write_connection() as connection:
        connection.execute("UPDATE conversations SET pid = NULL WHERE conv_id = ?", (conv.conv_id,))
    status = mcp_call("trio_status", conv_id=conv.conv_id, repo_path=str(store.repo_root), full=True)
    command = status["cancel_cmd"] + " --json"
    argv = ["powershell", "-NoProfile", "-Command", command] if status["command_shell"] == "powershell" else ["sh", "-c", command]
    result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", timeout=20, creationflags=CREATE_NO_WINDOW)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["error_code"] == "cancelled"
    assert store.get_conversation(conv.conv_id).error_code == "cancelled"


def test_apply_copies_ignored_outputs_with_per_file_conflict_checks(store):
    repo = store.repo_root
    (repo / ".git/info/exclude").write_text("results/\n", encoding="utf-8")
    (repo / "results").mkdir()
    (repo / "results/same.json").write_bytes(b"same")
    (repo / "results/conflict.json").write_bytes(b"caller's output")

    def edit(cwd):
        (cwd / "results").mkdir()
        (cwd / "results/new.json").write_bytes(b"\x00\xff")
        (cwd / "results/same.json").write_bytes(b"same")
        (cwd / "results/conflict.json").write_bytes(b"worker output")
        (cwd / "results/outside.json").write_bytes(b"outside")
        (cwd / "results/unmatched.txt").write_bytes(b"unmatched")
        (cwd / "results/cache.pyc").write_bytes(b"cache")
        (cwd / "tracked.txt").write_bytes(b"patch\n")

    conv = relay.dispatch_peer(store, prompt="Produce files", adapter_override=FakeAdapter(edit=edit)).conversation
    result = mcp_call("trio_apply", repo_path=str(repo), conv_id=conv.conv_id, include_ignored=["results/**/*.json"])
    assert result["status"] == "failed" and result["error_code"] == "ignored_files_refused"
    assert result["changed_paths"] == ["tracked.txt", "results/new.json", "results/outside.json"]
    assert [warning.split(":", 1)[0] for warning in result["warnings"][:2]] == [
        "results/conflict.json",
    ]
    assert (repo / "results/conflict.json").read_bytes() == b"caller's output"
    assert (repo / "results/new.json").read_bytes() == b"\x00\xff"
    assert not relay.cleanup_worktree(store, conv.conv_id)["cleaned"]
    command = [
        "apply", conv.conv_id, "--repo", str(repo), "--include-ignored", "results/**/*.json",
        "--include-ignored", "results/*.txt", "--overwrite-ignored",
    ]
    result = CliRunner().invoke(cli.app, command)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["ignored"]["copied_total"] == 2
    assert (repo / "results/conflict.json").read_bytes() == b"worker output"
    assert not (repo / "results/cache.pyc").exists()

    batch = Path(conv.cwd) / "results/batch"
    batch.mkdir()
    for index in range(35):
        (batch / f"{index}.json").touch()
    capped = relay.apply_worktree(store, conv.conv_id, include_ignored=["results/batch/*.json"])["ignored"]
    assert capped["copied_total"] == 35 and len(capped["copied"]) == 30
    assert mcp_call("trio_apply", repo_path=str(repo), conv_id=conv.conv_id, include_ignored=[".trio/**"])["error_code"] == "invalid_argument"


def test_apply_patch_conflict_copies_no_ignored_outputs(store):
    repo = store.repo_root
    (repo / ".git/info/exclude").write_text("artifact.*\n", encoding="utf-8")

    def edit(cwd):
        (cwd / "tracked.txt").write_bytes(b"worker edit\n")
        (cwd / "artifact.bin").write_bytes(b"output")

    conv = relay.dispatch_peer(store, prompt="Produce files", adapter_override=FakeAdapter(edit=edit)).conversation
    (repo / "tracked.txt").write_bytes(b"caller conflict\n")
    result = mcp_call("trio_apply", repo_path=str(repo), conv_id=conv.conv_id, include_ignored=["artifact.*"])
    assert result.get("error_code") == "operation_failed"
    assert not (repo / "artifact.bin").exists()


def test_worker_git_excludes_keep_generated_files_out_of_diff_and_apply(store):
    ignore = store.repo_root / ".git" / "info" / "exclude"
    ignore.write_bytes(b"existing.ignore")
    artifacts = [".pytest_tmp/report", ".pytest_cache/cache", "pkg/__pycache__/module", "pkg/module.pyc", "root.pyc"]

    def edit(cwd):
        for path in artifacts + ["existing.ignore", "deliver.txt"]:
            target = cwd / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"output")
        git(cwd, "add", "-f", "root.pyc")
        git(cwd, "commit", "-m", "Worker generated a cache file")

    conv = relay.dispatch_peer(store, prompt="Build", adapter_override=FakeAdapter(edit=edit)).conversation
    assert conv.changed_paths == ["deliver.txt"]
    assert not git(conv.cwd, "check-ignore", *artifacts, check=False).stdout
    assert ignore.read_bytes() == b"existing.ignore"
    patch, paths = workspace.worker_patch(Path(conv.cwd), conv.base_sha)
    assert paths == ["deliver.txt"] and not any(path.encode() in patch for path in artifacts)
    assert relay.apply_worktree(store, conv.conv_id)["files_touched"] == ["deliver.txt"]
    assert not any((store.repo_root / path).exists() for path in artifacts)
    assert ignore.read_bytes() == b"existing.ignore"


@pytest.mark.parametrize("via_gc", [False, True])
def test_legacy_exclude_cleanup_removes_only_the_exact_block(store, via_gc):
    exclude = store.repo_root / ".git/info/exclude"
    before = b"# user rules\r\n*.pyc\r\ncustom/\n"
    after = b"# user rules below the legacy block\n.pytest_tmp/\n"
    legacy = b".pytest_tmp/\n.pytest_cache/\n__pycache__/\n*.pyc\n"
    exclude.write_bytes(before + legacy + after)
    if via_gc:
        assert housekeeping.collect_garbage(store.repo_root)["ok"]
        assert exclude.read_bytes() == before + legacy + after
        assert housekeeping.collect_garbage(store.repo_root, apply=True)["ok"]
    else:
        relay.dispatch_peer(store, prompt="Build", adapter_override=FakeAdapter())
    assert exclude.read_bytes() == before + after


def test_doctor_reports_trio_disk_usage(store, monkeypatch):
    for adapter in (cli.ClaudeAdapter, cli.CodexAdapter, cli.AgyAdapter):
        monkeypatch.setattr(adapter, "health_check", lambda self: AdapterHealth(
            name=self.name, installed=True, authenticated=True,
        ))
    (store.logs_dir / "nested").mkdir(parents=True)
    (store.logs_dir / "nested" / "run.log").write_bytes(b"one")
    store.worktrees_dir.mkdir()
    (store.worktrees_dir / "worker").write_bytes(b"second")
    store.db_path.write_bytes(b"1234567")
    args = ["doctor", "--repo", str(store.repo_root)]
    result = CliRunner().invoke(cli.app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["disk_usage"] == {
        "path": str(store.trio_dir), "subdirectories": {"logs": 3, "worktrees": 6}, "total_bytes": 16,
    }
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0 and "worktrees" in result.stdout and "Total" in result.stdout




@pytest.mark.parametrize("layer", ["user", "repo"])
@pytest.mark.parametrize("section", ["dispatch", "dispatch.codex", "dispatch.claude", "dispatch.agy"])
def test_removed_blocks_config_is_rejected_before_merging_or_dispatch(store, isolated_home, layer, section):
    path = (isolated_home / ".trio-mcp" if layer == "user" else store.trio_dir) / "roles.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'[{section}]\nwrite_mode = "blocks"\n', encoding="utf-8")
    if layer == "user":
        store.trio_dir.mkdir(exist_ok=True)
        (store.trio_dir / "roles.toml").write_text(f'[{section}]\nwrite_mode = "direct"\n', encoding="utf-8")
    adapter = FakeAdapter()
    for action in (
        lambda: load_settings(store.repo_root),
        lambda: relay.dispatch_peer(store, prompt="Edit", adapter_override=adapter),
        lambda: cli.roles(repo=store.repo_root, json_out=True),
    ):
        with pytest.raises(ValueError, match='write_mode="blocks" has been removed') as error:
            action()
        assert "Remove write_mode" in str(error.value) and 'write_mode = "direct"' not in str(error.value)
    result = CliRunner().invoke(cli.app, ["roles", "--repo", str(store.repo_root)])
    assert isinstance(result.exception, ValueError)
    assert adapter.calls == [] and not store.db_path.exists()


@pytest.mark.parametrize("layer", ["user", "repo"])
@pytest.mark.parametrize("section,value", [
    ("harnesses", "allow_unsandboxed_write = false"),
    ("harnesses.claude", "allow_unsandboxed_write = false"),
    ("harnesses.agy", "allow_unsandboxed_write = false"),
    ("harnesses.codex", 'model = "old-model"'),
])
def test_removed_harnesses_config_preserves_write_opt_out_by_rejecting(store, isolated_home, layer, section, value):
    path = (isolated_home / ".trio-mcp" if layer == "user" else store.trio_dir) / "roles.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"[{section}]\n{value}\n", encoding="utf-8")
    if layer == "user":
        store.trio_dir.mkdir(exist_ok=True)
        (store.trio_dir / "roles.toml").write_text("[dispatch.claude]\nallow_unsandboxed_write = true\n", encoding="utf-8")
    for action in (
        lambda: load_settings(store.repo_root),
        lambda: relay.dispatch_peer(store, prompt="Edit", to="claude", adapter_override=FakeAdapter("claude")),
        lambda: cli.roles(repo=store.repo_root, json_out=True),
    ):
        with pytest.raises(ValueError, match=r"\[harnesses\] was removed") as error:
            action()
        assert "[dispatch.<h>] allow_unsandboxed_write = false" in str(error.value)
    assert not store.db_path.exists()


@pytest.mark.parametrize("location", ["columns", "data", "dispatch_details"])
def test_legacy_fields_are_readable_but_blocks_sessions_cannot_execute(store, location):
    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id="wrk_legacy_blocks", harness="claude", mode="dispatch", cwd=str(store.repo_root),
        remote_session_id="native-session", status="failed", original_prompt="Legacy request",
        diff_status="clean", error="Old failure", created_at=now, updated_at=now,
    )
    store.save_conversation(conv)
    legacy = dict(
        role="developer", write_mode="blocks", write_set=["src/**"], revise_count=2,
        clean_context=True, escalation_advisory="Old advisory", review_key="old-target",
    )
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        if location == "columns":
            for name, value in legacy.items():
                if name != "role":
                    conn.execute(f"ALTER TABLE conversations ADD COLUMN {name}")
                conn.execute(f"UPDATE conversations SET {name} = ?", (json.dumps(value) if isinstance(value, list) else value,))
        else:
            if location == "data":
                conn.execute("ALTER TABLE conversations ADD COLUMN data TEXT")
            conn.execute(f"UPDATE conversations SET {location} = ?", (json.dumps(legacy),))
    before = store.db_path.read_bytes()
    reader = TrioStore(store.repo_root, read_only=True)
    loaded = reader.get_conversation(conv.conv_id)
    assert loaded.write_mode == "blocks" and loaded.remote_session_id == "native-session"
    assert not loaded.resumable and not relay.retry_eligible(reader, loaded)
    assert loaded.role is None and not (legacy.keys() - {"role"}) & loaded.model_dump().keys()
    repo = {"repo_path": str(store.repo_root)}
    full = mcp_call("trio_status", conv_id=conv.conv_id, full=True, **repo)
    assert full["status"] == "failed" and not legacy.keys() & full.keys()
    assert mcp_call("trio_status", **repo)["conversations"][0]["conv_id"] == conv.conv_id
    cli_status = CliRunner().invoke(cli.app, ["status", conv.conv_id, "--repo", str(store.repo_root)])
    assert cli_status.exit_code == 0 and not (legacy.keys() - {"role"}) & json.loads(cli_status.output).keys()
    assert store.db_path.read_bytes() == before
    adapter = FakeAdapter("claude")
    for action in (
        lambda: relay.reply_peer(store, conv_id=conv.conv_id, message="Continue", adapter_override=adapter),
        lambda: relay.retry_peer(store, conv_id=conv.conv_id, adapter_override=adapter),
    ):
        with pytest.raises(ValueError, match='write_mode="blocks" has been removed'):
            action()
    for arguments in ({"message": "Continue"}, {}):
        result = mcp_call("trio_reply", conv_id=conv.conv_id, **repo, **arguments)
        assert result["error_code"] == "invalid_argument" and 'write_mode="blocks" has been removed' in result["error"]
    assert not adapter.calls and store.db_path.read_bytes() == before
    # Ordinary maintenance must not erase the replay guard.
    store.save_conversation(loaded)
    assert TrioStore(store.repo_root).get_conversation(conv.conv_id).write_mode == "blocks"


def test_default_effort_and_cli_roles_use_native_defaults(store):
    from trio_mcp.config import MODES, SUPPORTED_HARNESSES

    for harness in SUPPORTED_HARNESSES:
        for mode in MODES:
            assert run_defaults({}, mode, harness).effort is None
        adapter = FakeAdapter(harness)
        conv = relay.ask_peer(store, prompt="Read", to=harness, adapter_override=adapter).conversation
        relay.reply_peer(store, conv_id=conv.conv_id, message="Continue", adapter_override=adapter)
        assert all(call["effort"] is None for call in adapter.calls)
    result = CliRunner().invoke(cli.app, ["roles", "--repo", str(store.repo_root), "--json"])
    assert result.exit_code == 0
    profiles = json.loads(result.output)
    assert list(profiles) == list(config.ROLE_MODES)
    assert all(cfg["effort"] is None for cfg in profiles.values())
    status = mcp_call("trio_status", repo_path=str(store.repo_root))
    for role, profile in profiles.items():
        assert status["roles"][role].items() >= profile.items()


@pytest.mark.parametrize("harness", ["codex", "claude", "agy"])
@pytest.mark.parametrize("effort", [None, "high"])
def test_adapters_only_override_effort_when_explicit(tmp_path, harness, effort):
    module = {"codex": codex, "claude": claude, "agy": agy}[harness]
    adapter_type = {"codex": codex.CodexAdapter, "claude": claude.ClaudeAdapter, "agy": agy.AgyAdapter}[harness]
    output = {
        "codex": '{"type":"item.completed","item":{"type":"agent_message","text":"Done"}}',
        "claude": '{"result":"Done"}',
        "agy": '{"event":"result","result":{"status":"SUCCESS","response":"Done"}}',
    }[harness]
    with (
        patch.object(module, "run_cli_subprocess", return_value=ProcessResult(0, output, "", 0)) as run,
        patch.object(module, "find_agy_binary", return_value="agy", create=True),
        patch.object(module, "resolve_cli_command", side_effect=lambda name, args: ([name, *args], name), create=True),
    ):
        adapter_type().run_turn(prompt="Read", cwd=tmp_path, logs_dir=tmp_path / "logs", run_id="native", effort=effort)
    argv = run.call_args.kwargs["argv"]
    assert (any("effort" in arg for arg in argv)) is (effort is not None)


def test_split_modules_import_independently_without_cycles():
    modules = ("delivery", "review", "runner", "relay", "worker", "housekeeping", "cli", "mcp_server")
    for first in modules:
        imports = [first, *(module for module in modules if module != first)]
        code = "import importlib; " + "; ".join(f"importlib.import_module('trio_mcp.{module}')" for module in imports)
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("mode", ["ask", "design_doc"])
def test_agy_read_only_resume_preserves_scratch_files_and_native_session(store, mode):
    (store.repo_root / "tracked.txt").write_text("review this edit\n", encoding="utf-8")
    calls = []

    def run(**kwargs):
        cwd, argv = kwargs["cwd"], kwargs["argv"]
        calls.append(kwargs)
        assert cwd.parent == store.scratch_ctx_dir
        assert (cwd / ".git/HEAD").read_text(encoding="utf-8") == "ref: refs/heads/main\n"
        assert "--sandbox" in argv
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert settings["permissions"]["allow"] == [f"write_file({cwd.as_posix()})"]
        scratch_file = cwd / "research.tmp"
        if len(calls) == 1:
            scratch_file.write_text("saved research", encoding="utf-8")
        else:
            assert scratch_file.read_text(encoding="utf-8") == "saved research"
            assert argv[argv.index("--resume") + 1] == "native-id"
        output = {"event": "result", "result": {"status": "SUCCESS", "response": "PASS", "conversation_id": "native-id"}}
        return ProcessResult(0, json.dumps(output), "", 0)

    with patch.object(agy, "find_agy_binary", return_value="agy"), patch.object(agy, "run_cli_subprocess", side_effect=run):
        if mode == "ask":
            first = relay.ask_peer(store, prompt="Research", to="agy")
        else:
            user_roles("[roles.design]\nallow_design_doc = true")
            first = relay.dispatch_peer(store, prompt="Draft", design_doc="plan.md")
        resumed = relay.reply_peer(store, conv_id=first.conversation.conv_id, message="Continue")
    assert resumed.conversation.status == "done" and len(calls) == 2
    assert calls[0]["cwd"] == calls[1]["cwd"]
    assert all(call["strip_env_prefixes"] == ("GIT_",) for call in calls)


def test_snapshot_preparation_does_not_block_ask_review_status_or_pid_updates(store, monkeypatch):
    ready = relay.dispatch_peer(store, prompt="Edit", adapter_override=FakeAdapter(edit=commit_edit)).conversation
    helper = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from trio_mcp import delivery, worker\n"
        "from trio_mcp.adapters import TurnResult\n"
        "create = delivery._create_isolated_worktree\n"
        "def prepare(*args):\n"
        " result = create(*args)\n"
        " root = Path(sys.argv[1]) / '.trio'\n"
        " (root / 'prep.started').touch()\n"
        " while not (root / 'prep.release').exists(): time.sleep(0.01)\n"
        " return result\n"
        "delivery._create_isolated_worktree = prepare\n"
        "class Adapter:\n"
        " name = 'codex'\n"
        " def run_turn(self, **kwargs): return TurnResult(adapter_name=self.name, ok=True, response_text='Done')\n"
        "raise SystemExit(worker.run_background_job(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), Adapter()))\n"
    )
    processes = []
    real_popen = subprocess.Popen

    def launch(argv, **kwargs):
        proc = real_popen([sys.executable, "-c", helper, *argv[-3:]], **kwargs)
        processes.append(proc)
        return proc

    monkeypatch.setattr(runner, "subprocess", SimpleNamespace(**{**vars(subprocess), "Popen": launch}))
    conv = relay.dispatch_peer(store, prompt="Prepare snapshot", snapshot="working", background=True).conversation
    completed, acquired = Event(), Event()
    results, errors = {}, []

    def check_database():
        try:
            writer = TrioStore(store.repo_root)
            results["ask"] = relay.ask_peer(writer, prompt="Quick question", adapter_override=FakeAdapter()).conversation
            results["review"] = review.prepare_review(TrioStore(store.repo_root))[0]
            writer.set_worker_pid(conv.conv_id, conv.run_id, conv.pid)
            results["status"] = mcp_call("trio_status", conv_id=conv.conv_id, repo_path=str(store.repo_root))
        except Exception as exc:
            errors.append(exc)
        finally:
            completed.set()

    def check_worktree_lock():
        results["applied"] = delivery.apply_worktree(TrioStore(store.repo_root), ready.conv_id)
        acquired.set()

    checks = []
    try:
        deadline = time.monotonic() + 10
        while not (store.trio_dir / "prep.started").exists() and time.monotonic() < deadline and processes[0].poll() is None:
            time.sleep(0.02)
        assert (store.trio_dir / "prep.started").exists(), runner.read_log_tail(store, conv, 20)
        checks = [Thread(target=check_database), Thread(target=check_worktree_lock)]
        for check in checks:
            check.start()
        assert completed.wait(5), "SQLite operations blocked behind worktree preparation"
        assert not errors
        assert results["ask"].status == "done" and results["review"].verdict == "UNKNOWN"
        assert results["status"]["status"] == "running" and "wait_cmd" not in results["status"]
        assert not acquired.is_set(), "The file lock did not serialize cross-process worktree operations"
    finally:
        (store.trio_dir / "prep.release").touch()
        for check in checks:
            check.join(timeout=10)
        try:
            processes[0].wait(timeout=10)
        finally:
            if processes[0].poll() is None:
                runner._terminate_process_by_pid(processes[0].pid)
                processes[0].wait(timeout=5)
    assert acquired.is_set() and processes[0].returncode == 0 and results["applied"]["ok"]
    final = store.get_conversation(conv.conv_id)
    assert final.status == "done"
    assert (Path(final.cwd) / "tracked.txt").read_text(encoding="utf-8") == "baseline\n"
    assert (store.repo_root / "tracked.txt").read_text(encoding="utf-8") == "committed worker edit\n"


@pytest.mark.parametrize("error", [sqlite3.OperationalError, sqlite3.IntegrityError, sqlite3.DatabaseError])
def test_mcp_sqlite_errors_are_structured(store, error):
    with patch.object(mcp_server, "_get_store", side_effect=error("database unavailable")):
        result = mcp_call("trio_status", conv_id="conv_db", repo_path=str(store.repo_root))
    assert result["status"] == "failed" and result["error_code"] == "operation_failed"
    assert result["error"] == "database unavailable" and result["conv_id"] == "conv_db"


@pytest.mark.parametrize("role,limit", [("technical", 4000), ("design", 6000)])
@pytest.mark.parametrize("over_limit", [False, True])
def test_compact_status_marks_only_actual_truncation(store, role, limit, over_limit):
    conv = save_running(store, "conv_truncated")
    conv.mode, conv.status, conv.role = "ask", "done", role
    conv.last_response = text = "x" * (limit + int(over_limit))
    store.save_conversation(conv)
    store.write_response(conv)
    result = mcp_call("trio_status", conv_id=conv.conv_id, repo_path=str(store.repo_root))
    expected = {"conv_id": conv.conv_id, "repo": str(store.repo_root), "status": "done", "summary": text}
    if over_limit:
        expected.update(summary=text[:300], truncated=True, response_chars=len(text),
                        response_path=str(store.response_path(conv.conv_id)))
    assert result == expected
    for options in ({"full": True}, {"row": True}):
        detailed = formatting.conversation_result(store, conv, **options)
        assert "truncated" not in detailed and "response_chars" not in detailed


@pytest.mark.parametrize("state", ["ready", "applied", "running", "failed", "acceptance_failed", "clean", "in_place", "ask"])
def test_apply_cue_only_for_finished_unapplied_changed_worktree(store, state):
    conv = save_running(store, "wrk_apply_cue")
    conv.status, conv.diff_status = "done", "changed"
    conv.worktree_path = str(store.worktrees_dir / conv.conv_id)
    conv.last_response = "Changes ready"
    if state == "applied":
        conv.applied_at = utc_now_iso()
    elif state in {"running", "failed"}:
        conv.status = state
    elif state == "acceptance_failed":
        conv.error_code = "acceptance_failed"
    elif state == "clean":
        conv.diff_status = "clean"
    elif state == "in_place":
        conv.worktree_path = None
    elif state == "ask":
        conv.mode = "ask"
    for full in (False, True):
        result = formatting.conversation_result(store, conv, full=full)
        assert result.get("next") == ("trio_apply" if state == "ready" else None)
    assert "next" not in formatting.conversation_result(store, conv, row=True)


@pytest.mark.parametrize("event,expected", [
    ({"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "Live answer"}}}, "Live answer"),
    ({"type": "assistant", "message": {"content": [{"type": "text", "text": "Final answer"}]}}, "Final answer"),
    ({"type": "result", "result": "Claude result"}, "Claude result"),
    ({"type": "item.completed", "item": {"type": "agent_message", "text": "Codex answer"}}, "Codex answer"),
    ({"type": "item.completed", "item": {"type": "error", "message": "Item error"}}, "Item error"),
    ({"type": "turn.failed", "error": {"message": "Turn error"}}, "Turn error"),
    ({"type": "error", "message": "CLI error"}, "CLI error"),
    ({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "Agy answer"}}, "Agy answer"),
    ({"event": "result", "result": {"response": "Agy result"}}, "Agy result"),
    ({"type": "system", "text": "metadata"}, ""),
    ({"type": "stream_event", "event": {"delta": {"type": "input_json_delta", "partial_json": "{}"}}}, ""),
    ({"type": "thread.started"}, ""), ({"type": "item.started"}, ""),
    ({"type": "turn.started"}, ""), ({"type": "content_block_start"}, ""),
    ({"type": "message_delta"}, ""), ({"type": "rate_limit_event"}, ""),
])
def test_live_log_event_text(event, expected):
    assert runner._readable_log_line(json.dumps(event)) == expected


def test_log_tail_filters_noise_before_selecting_lines_and_full_success_omits_it(store):
    conv = save_running(store, "conv_live_text")
    conv.run_id = "ask_conv_live_text"
    log = store.logs_dir / f"{conv.run_id}.stdout.log"
    tokens = [
        {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": chunk}}}
        for chunk in ("Useful", " ", "live", " ", "text\nSecond", " ", "line")
    ]
    noise = [{"type": "system"}, {"type": "stream_event", "event": {"type": "message_stop"}}] * 100
    log.write_text("\n".join(map(json.dumps, [*tokens, *noise])), encoding="utf-8")
    assert runner.read_log_tail(store, conv, 1) == "Second line"
    assert runner.read_log_tail(store, conv, 2) == "Useful live text\nSecond line"
    assert formatting.conversation_result(store, conv, full=True)["log_tail"] == "Useful live text\nSecond line"
    conv.status, conv.last_response = "done", "Final answer"
    assert "log_tail" not in formatting.conversation_result(store, conv, full=True)
    conv.error_code = "acceptance_failed"
    assert "log_tail" in formatting.conversation_result(store, conv, full=True)


@pytest.mark.parametrize("ok,timed_out,error_code,run_check", [
    (False, False, None, False), (True, True, None, False),
    (True, False, "host_limit", False), (True, False, None, True),
])
def test_finish_dispatch_collects_diff_before_acceptance_and_skips_failed_turns(store, ok, timed_out, error_code, run_check):
    conv = save_running(store, "wrk_accept_skip")
    conv.accept_cmd = [sys.executable, "-c", "print('check')"]
    conv.acceptance = AcceptanceResult(cmd=conv.accept_cmd, exit_code=0, tail="stale check")
    before = workspace.file_fingerprints(store.repo_root)
    (store.repo_root / "tracked.txt").write_text("worker changes\n", encoding="utf-8")
    turn = TurnResult(adapter_name="codex", ok=ok, timed_out=timed_out, error_code=error_code)

    def accept(*args):
        assert conv.diff_status == "changed" and conv.changed_paths == ["tracked.txt"]
        return AcceptanceResult(cmd=conv.accept_cmd, exit_code=0, tail="checked")

    with patch.object(delivery, "run_acceptance", side_effect=accept) as run:
        delivery.finish_dispatch(conv, turn, store.repo_root, before, 30, store.repo_root)
    assert bool(run.call_count) == run_check
    assert conv.changed_paths == ["tracked.txt"] and conv.diff_status == "changed"
    assert (conv.acceptance is not None) == run_check


@pytest.mark.parametrize("disappears_at", ["lstat", "copy", "copymode"])
def test_working_snapshot_skips_disappearing_untracked_files(store, monkeypatch, disappears_at):
    missing = store.repo_root / "temp.txt"
    missing.write_text("temporary", encoding="utf-8")
    (store.repo_root / "keep.txt").write_text("keep", encoding="utf-8")
    if disappears_at == "lstat":
        original = Path.lstat

        def lstat(path, *args, **kwargs):
            if path == missing:
                raise FileNotFoundError(str(path))
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", lstat)
    elif disappears_at == "copy":
        original = Path.open

        def open_file(path, *args, **kwargs):
            if path == missing and args and args[0] == "rb":
                path.unlink()
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", open_file)
    else:
        original = shutil.copymode

        def copymode(source, target, *args, **kwargs):
            if source == missing:
                source.unlink()
            return original(source, target, *args, **kwargs)

        monkeypatch.setattr(shutil, "copymode", copymode)
    conv = relay.dispatch_peer(store, prompt="Snapshot", snapshot="working", adapter_override=FakeAdapter()).conversation
    assert conv.status == "done" and "temp.txt" in conv.snapshot_skipped_paths
    assert not (Path(conv.cwd) / "temp.txt").exists()
    assert (Path(conv.cwd) / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert "temp.txt" not in git(Path(conv.cwd), "ls-files").stdout


@pytest.mark.parametrize("target,installed,fails,expected", [
    ("all", {"codex"}, False, 0), ("all", set(), False, 0),
    ("claude", set(), False, 1), ("codex", {"codex"}, True, 1),
    ("all", {"claude", "codex"}, True, 1),
])
def test_setup_mcp_skips_optional_missing_clis(store, monkeypatch, target, installed, fails, expected):
    monkeypatch.setenv("CODEX_HOME", str(Path.home() / ".codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(Path.home()))
    with (
        patch.object(cli, "_resolve_trio_executable", return_value="trio"),
        patch.object(cli, "resolve_cli_command", side_effect=lambda name, args: ([name, *args], name) if name in installed else ([], None)),
        patch.object(cli.subprocess, "run", side_effect=lambda argv, **kwargs: simulate_mcp_registration(argv, fails=fails)) as run,
    ):
        result = CliRunner().invoke(cli.app, ["setup-mcp", "--target", target, "--apply"])
    assert result.exit_code == expected
    if target == "all":
        assert "antigravity registered" in result.output
        for missing in {"claude", "codex"} - installed:
            assert f"SKIPPED {missing}" in result.output
        if not fails:
            assert "FAILED" not in result.output
        assert run.call_count == len(installed)
    else:
        assert "FAILED" in result.output


def test_setup_mcp_fails_when_no_target_succeeds(isolated_home):
    ag_path = isolated_home / ".gemini/config/mcp_config.json"
    ag_path.parent.mkdir(parents=True)
    ag_path.write_text("[]", encoding="utf-8")
    with patch.object(cli, "_resolve_trio_executable", return_value="trio"), patch.object(cli, "resolve_cli_command", return_value=([], None)):
        result = CliRunner().invoke(cli.app, ["setup-mcp", "--target", "all", "--apply"])
    assert result.exit_code == 1 and "FAILED antigravity" in result.output and "SKIPPED codex" in result.output


@pytest.mark.parametrize("error", [RuntimeError("state unavailable"), OSError("state unavailable")])
@pytest.mark.parametrize("flag", [None, "--json", "--compact"])
def test_cli_wait_handles_state_errors_without_traceback(store, error, flag):
    with patch.object(cli, "wait_for_conversation", side_effect=error):
        result = CliRunner().invoke(cli.app, ["wait", "conv_error", "--repo", str(store.repo_root), *([flag] if flag else [])])
    assert result.exit_code == 1 and "state unavailable" in result.output
    assert "Traceback" not in result.output and isinstance(result.exception, SystemExit)
    if flag == "--json":
        assert json.loads(result.output) == {"ok": False, "error_code": "operation_failed", "error": "state unavailable"}
    elif flag == "--compact":
        assert json.loads(result.output) == {
            "status": "failed", "conv_id": "conv_error", "error_code": "operation_failed", "error": "state unavailable",
        }


@pytest.mark.parametrize("operation", ["apply", "cleanup", "gc", "light_gc"])
def test_partial_worktree_git_metadata_does_not_query_parent_repo(store, monkeypatch, operation):
    conv = relay.dispatch_peer(store, prompt="Edit", adapter_override=FakeAdapter(edit=commit_edit)).conversation
    if operation in {"gc", "light_gc"}:
        relay.apply_worktree(store, conv.conv_id)
        conv = store.get_conversation(conv.conv_id)
        conv.applied_at = conv.updated_at = "2000-01-01T00:00:00+00:00"
        store.save_conversation(conv)
    path = Path(conv.cwd)
    (path / ".git").unlink()
    parent_head = git(store.repo_root, "rev-parse", "HEAD").stdout
    if operation in {"apply", "cleanup"}:
        with pytest.raises(RuntimeError, match="no longer a Git root"):
            (delivery.apply_worktree if operation == "apply" else delivery.cleanup_worktree)(store, conv.conv_id)
    elif operation == "gc":
        report = housekeeping.collect_garbage(store.repo_root, apply=True)
        assert not report["ok"] and "no longer a Git root" in " ".join(report["errors"])
    else:
        housekeeping.collect_light_garbage(store.repo_root)
    assert path.is_dir() and not store.get_conversation(conv.conv_id).cleaned
    assert git(store.repo_root, "rev-parse", "HEAD").stdout == parent_head


def test_worktree_lock_rejects_inverted_lock_order_and_reexports_are_identical(store):
    store.init_workspace()
    with store.write_transaction(), pytest.raises(RuntimeError, match="before write_transaction"):
        with store.worktree_lock():
            pytest.fail("inverted lock order was accepted")
    with store.worktree_lock(), store.write_transaction():
        assert store.list_conversations() == []
    assert relay.apply_worktree is delivery.apply_worktree
    assert relay.cleanup_worktree is delivery.cleanup_worktree


def test_standard_signature_adapter_does_not_receive_optional_kwargs(store, tmp_path):
    class StandardAdapter:
        name = "claude"

        def run_turn(self, *, prompt, cwd, sandbox, session_id, model, effort, logs_dir, run_id, timeout_sec):
            assert cwd.is_dir() and sandbox == "workspace-write"
            return TurnResult(adapter_name=self.name, ok=True, response_text="Done")

    inputs = tmp_path / "inputs"
    inputs.mkdir()
    out = relay.dispatch_peer(store, prompt="Edit", to="claude", extra_read_dirs=[str(inputs)], use_worktree=True,
                              adapter_override=StandardAdapter())
    assert out.conversation.status == "done"


def test_gc_rechecks_artifact_owners_when_a_reply_starts_during_git_scan(store, detached_worker, monkeypatch):
    conv = relay.ask_peer(store, prompt="Ask", adapter_override=FakeAdapter()).conversation
    scratch = store.scratch_ctx_dir / conv.conv_id
    scratch.mkdir()
    conv.cwd, conv.updated_at = str(scratch), "2000-01-01T00:00:00+00:00"
    store.save_conversation(conv)
    old_log = store.logs_dir / f"{conv.run_id}.stdout.log"
    old_log.write_text("retained log", encoding="utf-8")
    get_worktrees = housekeeping._git_worktrees

    def resume_during_scan(scanning_store):
        result = get_worktrees(scanning_store)
        relay.reply_peer(store, conv_id=conv.conv_id, message="Continue", background=True)
        return result

    monkeypatch.setattr(housekeeping, "_git_worktrees", resume_during_scan)
    report = housekeeping.collect_garbage(store.repo_root, apply=True, prune_db=True)
    assert report["ok"] and store.get_conversation(conv.conv_id).status == "queued"
    assert old_log.is_file() and scratch.is_dir()


@pytest.mark.parametrize("extension", [".cmd", ".bat"])
def test_acceptance_rejects_windows_batch_wrappers_with_clear_error(store, extension):
    windows = SimpleNamespace(**{**vars(os), "name": "nt"})
    with patch.object(acceptance, "os", windows), pytest.raises(ValueError, match=r"\.cmd/\.bat batch wrappers are not supported by accept_cmd"):
        acceptance._host_command([f"check{extension}"], store.repo_root, store.repo_root)


@pytest.mark.parametrize("change", ["cancelled", "terminal", "new_run"])
def test_worker_rechecks_state_after_preparation_and_reclaims_new_worktree(store, detached_worker, monkeypatch, change):
    conv = relay.dispatch_peer(store, prompt="Prepare", snapshot="working", background=True).conversation
    prepare = worker.prepare_dispatch_worktree

    def prepare_then_change(preparing_store, preparing_conv):
        prepare(preparing_store, preparing_conv)
        with preparing_store.write_transaction():
            latest = preparing_store.get_conversation(conv.conv_id)
            if change == "cancelled":
                latest.status, latest.error_code = "failed", "cancelled"
            elif change == "terminal":
                latest.status = "failed"
            else:
                latest.run_id = "a_newer_run"
            preparing_store.save_conversation(latest)

    monkeypatch.setattr(worker, "prepare_dispatch_worktree", prepare_then_change)
    adapter = FakeAdapter()
    assert worker.run_background_job(store.repo_root, conv.conv_id, detached_worker[conv.conv_id], adapter) == 1
    latest = store.get_conversation(conv.conv_id)
    assert not adapter.calls and latest.worktree_path is None
    assert not (store.worktrees_dir / conv.conv_id).exists()
    assert git(store.repo_root, "show-ref", "--verify", f"refs/heads/trio/{conv.conv_id}", check=False).returncode
    if change == "new_run":
        assert latest.run_id == "a_newer_run" and latest.status == "queued"


def test_initialized_database_with_cold_cache_only_reads_schema(store, monkeypatch):
    store.init_workspace()
    monkeypatch.delitem(store_module._INITIALIZED_DBS, store.db_path)
    statements = []
    connect = TrioStore._connect

    def traced_connect(writer):
        conn = connect(writer)
        conn.set_trace_callback(statements.append)
        return conn

    with patch.object(TrioStore, "_connect", traced_connect):
        TrioStore(store.repo_root).init_workspace()
    assert statements and all(statement.startswith("PRAGMA ") for statement in statements)


def test_review_in_existing_worktree_coordinates_with_delivery_lock(store, monkeypatch):
    conv = relay.dispatch_peer(store, prompt="Edit", adapter_override=FakeAdapter(edit=commit_edit)).conversation
    starting, entered = Event(), Event()
    start = runner._start_conversation
    results = []

    def signal_start(*args):
        starting.set()
        return start(*args)

    monkeypatch.setattr(runner, "_start_conversation", signal_start)

    def review_worktree():
        results.append(relay.review_diff(TrioStore(store.repo_root), target_conv_id=conv.conv_id,
                                       adapter_override=FakeAdapter(response="PASS", edit=lambda cwd: entered.set())))

    with store.worktree_lock():
        check = Thread(target=review_worktree)
        check.start()
        assert starting.wait(5)
        assert not entered.wait(0.1)
        assert store.get_conversation(conv.conv_id).status == "done"
    check.join(5)
    assert not check.is_alive() and entered.is_set() and results[0].verdict == "PASS"


@pytest.mark.parametrize("kill_fails", [False, True])
def test_cancel_stops_a_newly_published_pid_outside_sqlite_before_saving(store, monkeypatch, kill_fails):
    conv = save_running(store, "conv_pid_handoff", pid=111)
    stopped = []

    def terminate(pid):
        assert store._transaction.get() is None
        assert store.get_conversation(conv.conv_id).status == "running"
        stopped.append(pid)
        if pid == 111:
            latest = store.get_conversation(conv.conv_id)
            latest.pid = 222
            store.save_conversation(latest)
        elif kill_fails:
            raise RuntimeError("Could not stop process")

    monkeypatch.setattr(runner, "_terminate_process_by_pid", terminate)
    if kill_fails:
        with pytest.raises(RuntimeError, match="Could not stop process"):
            runner.cancel_conversation(store, conv.conv_id)
        assert store.get_conversation(conv.conv_id).status == "running"
    else:
        assert runner.cancel_conversation(store, conv.conv_id).error_code == "cancelled"
    assert stopped == [111, 222]
