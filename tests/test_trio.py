import asyncio
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from trio_mcp import cli, relay, worker
from trio_mcp.adapters import agy
from trio_mcp.adapters.base import AdapterHealth, TurnResult
from trio_mcp.adapters.process import ProcessResult, build_clean_env, run_cli_subprocess
from trio_mcp.config import load_roles, resolve_target
from trio_mcp.mcp_server import mcp
from trio_mcp.store import ConversationRecord, TrioStore, utc_now_iso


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
        ["git", "-C", str(repo), *args], check=check, capture_output=True, text=True, encoding="utf-8"
    )


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    user_home = tmp_path / "user"
    user_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: user_home))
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


def mcp_call(name, **arguments):
    response = asyncio.run(mcp.call_tool(name, arguments))
    assert not response.is_error
    return json.loads(response.content[0].text)


def wait_for_worker(store, conv_id):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        conv = relay.refresh_worker_status(store, store.get_conversation(conv_id))
        if conv.status != "running":
            return conv
        time.sleep(0.05)
    worker_log = store.logs_dir / f"{conv_id}.worker.log"
    pytest.fail(f"Worker {conv_id} did not finish. Worker log: {worker_log.read_text(encoding='utf-8')}")


def test_roles_merge_defaults_user_and_repo(store, isolated_home):
    user_config = isolated_home / ".trio-mcp" / "roles.toml"
    user_config.parent.mkdir()
    user_config.write_text(
        '[roles.strategist]\nharness = "CLAUDE"\neffort = "high"\ntimeout_sec = 44\n', encoding="utf-8"
    )
    store.init_workspace()
    (store.trio_dir / "roles.toml").write_text(
        '[roles.strategist]\nmodel = "repo-model"\ntimeout_sec = 55\n'
        '[roles.coder]\neffort = "medium"\n', encoding="utf-8"
    )

    harness, role, preset = resolve_target(None, " Strategist ", store.repo_root)
    assert (harness, role) == ("claude", "strategist")
    assert (preset.model, preset.effort, preset.timeout_sec, preset.clean_context) == ("repo-model", "high", 55, True)
    assert resolve_target("agy", "strategist", store.repo_root)[0] == "agy"
    assert load_roles(store.repo_root)["coder"].effort == "medium"
    assert load_roles()["strategist"].timeout_sec == 44
    assert load_roles()["coder"].effort == "xhigh"


def test_workspace_sets_gitignore_and_keeps_existing_contents(store):
    store.init_workspace()
    ignore_file = store.trio_dir / ".gitignore"
    assert ignore_file.read_bytes() == b"*\n"
    (store.logs_dir / "example.log").write_text("internal", encoding="utf-8")
    assert git(store.repo_root, "status", "--porcelain").stdout == ""

    ignore_file.write_bytes(b"*\n# user comment\n")
    TrioStore(store.repo_root).init_workspace()
    assert ignore_file.read_bytes() == b"*\n# user comment\n"


def test_legacy_sqlite_schema_migrates_without_losing_records(store):
    store.trio_dir.mkdir()
    with sqlite3.connect(store.db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE conversations (
                conv_id TEXT PRIMARY KEY, harness TEXT NOT NULL, role TEXT, mode TEXT NOT NULL,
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

    conv = store.get_conversation("old")
    assert conv.remote_session_id == "old-session"
    assert (conv.effort, conv.model, conv.timeout_sec, conv.base_sha) == (None, None, None, None)
    result = relay.reply_peer(store, conv_id="old", message="Continue", adapter_override=FakeAdapter())
    assert result.conversation.effort == "medium"
    assert result.conversation.timeout_sec == 300
    reopened = TrioStore(store.repo_root)
    assert reopened.get_conversation("old").turn_count == 2
    assert reopened.get_revise_count("legacy-hash") == 1
    assert reopened.record_review_outcome("stable-key", "REVISE") == 1


def test_ask_and_reply_reuse_scratch_session_and_persist_overrides(store):
    seen_contents = []
    adapter = FakeAdapter("agy", edit=lambda cwd: seen_contents.append(list(cwd.iterdir())))
    out = relay.ask_peer(
        store, prompt="Suggest ideas", model="first-model", effort="low", timeout_sec=48, adapter_override=adapter
    )
    conv = TrioStore(store.repo_root).get_conversation(out.conversation.conv_id)
    scratch = Path(conv.cwd)
    assert scratch.parent == store.scratch_ctx_dir
    assert conv.clean_context and seen_contents == [[]]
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
    assert conv.status == "active"
    assert adapter.calls[0]["sandbox"] == "workspace-write"
    assert git(Path(conv.cwd), "status", "--porcelain").stdout == ""
    assert git(store.repo_root, "status", "--porcelain").stdout == ""
    assert "tracked.txt" in conv.diff_stat
    assert "+committed worker edit" in outcome.diff_excerpt
    assert "+committed worker edit" in relay.get_worktree_diff(store, conv.conv_id)[2]

    followup = FakeAdapter()
    replied = relay.reply_peer(store, conv_id=conv.conv_id, message="Explain the edit", adapter_override=followup)
    assert "+committed worker edit" in replied.diff_excerpt
    assert followup.calls[0]["effort"] == "xhigh"
    reviewer = FakeAdapter(response="**PASS**")
    assert relay.review_diff(store, target_conv_id=conv.conv_id, adapter_override=reviewer).verdict == "PASS"
    assert "+committed worker edit" in reviewer.calls[0]["prompt"]


def test_git_diff_truncates_and_previews_nested_untracked_files(store):
    repo = store.repo_root
    untracked = repo / "nested folder"
    untracked.mkdir()
    (untracked / "extra note.txt").write_text("untracked preview", encoding="utf-8")
    assert "untracked preview" in relay.capture_git_diff(repo)[1]
    (repo / "tracked.txt").write_text("x" * 20000, encoding="utf-8")
    stat, excerpt = relay.capture_git_diff(repo)
    assert "tracked.txt" in stat
    assert len(excerpt) == 16000
    assert "[TRUNCATED diff from " in excerpt


def test_git_diff_handles_unborn_head(tmp_path):
    git(tmp_path, "init")
    (tmp_path / "staged.txt").write_text("first edit", encoding="utf-8")
    git(tmp_path, "add", "staged.txt")
    stat, excerpt = relay.capture_git_diff(tmp_path)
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
        assert store.get_conversation(conv.conv_id).status == "active"
        result = relay.cleanup_worktree(store, conv.conv_id, force=True)
    assert result["cleaned"] and result["removed_worktree"] and result["deleted_branch"]
    assert not Path(conv.cwd).exists()
    assert git(store.repo_root, "show-ref", "--verify", f"refs/heads/{conv.branch_name}", check=False).returncode
    assert store.get_conversation(conv.conv_id).status == "cleaned"


@pytest.mark.parametrize(
    "response,verdict",
    [
        ("Here are my findings.\nVerdict: **pAsS**", "PASS"),
        ("# __\x60revise\x60__\nPASS after edits", "REVISE"),
        ("Bypass these notes.\n### \x60PASS\x60", "PASS"),
        ("This surpassed expectations.", "REVISE"),
        ("", "REVISE"),
    ],
)
def test_parse_review_verdict(response, verdict):
    assert relay._parse_review_verdict(response) == verdict


@pytest.mark.parametrize("target_worktree", [False, True])
def test_review_escalates_after_two_revisions_of_same_target(store, target_worktree):
    target_id = None
    root = store.repo_root
    if target_worktree:
        conv = relay.dispatch_peer(store, prompt="Edit", adapter_override=FakeAdapter()).conversation
        target_id, root = conv.conv_id, Path(conv.cwd)
    tracked = root / "tracked.txt"
    reviewer = FakeAdapter(response="Verdict: **REVISE**")
    tracked.write_text("first edit\n", encoding="utf-8")
    first = relay.review_diff(store, target_conv_id=target_id, adapter_override=reviewer)
    assert first.revise_count == 1 and first.escalation_advisory is None

    tracked.write_text("second edit\n", encoding="utf-8")
    second = relay.review_diff(store, target_conv_id=target_id, adapter_override=reviewer)
    assert second.diff_excerpt != first.diff_excerpt
    assert second.revise_count == 2 and "human judgment" in second.escalation_advisory
    reviewer.response = "Verdict: \x60PASS\x60"
    assert relay.review_diff(store, target_conv_id=target_id, adapter_override=reviewer).revise_count == 0
    reviewer.response = "REVISE"
    assert relay.review_diff(store, target_conv_id=target_id, adapter_override=reviewer).revise_count == 1


def test_windows_non_codex_write_guard(store):
    # Patch relay.os.name without changing pathlib or subprocess on the test platform.
    with patch.object(relay.os, "name", "nt"):
        adapter = FakeAdapter("claude")
        with pytest.raises(PermissionError, match="lacks an OS write sandbox"):
            relay.dispatch_peer(store, prompt="Edit", to="claude", adapter_override=adapter)
        assert not adapter.calls
        out = relay.dispatch_peer(
            store, prompt="Edit", to="claude", allow_unsandboxed_write=True, adapter_override=adapter
        )
    assert out.conversation.harness == "claude"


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
    save_running(store, "wrk_good", pid=os.getpid())
    assert worker.run_background_job(store.repo_root, "wrk_good", job_file, adapter_override=FakeAdapter()) == 0
    assert store.get_conversation("wrk_good").status == "active"

    # Spawn a short-lived process, wait for it to exit, then verify orphan detection marks it failed.
    dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_proc.wait(timeout=10)
    save_running(store, "wrk_orphan", pid=dead_proc.pid)
    refreshed = relay.refresh_worker_status(store, store.get_conversation("wrk_orphan"))
    assert refreshed.status == "failed"
    assert "orphaned" in (refreshed.error or "").lower()


def test_process_timeout_and_missing_cwd(tmp_path):
    missing = run_cli_subprocess(argv=[sys.executable, "-c", "pass"], cwd=tmp_path / "nope", timeout_sec=5)
    assert missing.returncode == -1
    assert "does not exist" in missing.stderr

    timed_out = run_cli_subprocess(
        argv=[sys.executable, "-c", "import time; time.sleep(10)"],
        cwd=tmp_path,
        timeout_sec=1,
    )
    assert timed_out.returncode == -1
    assert "timed out" in timed_out.stderr.lower()


def test_mcp_server_tools_and_structured_errors(store):
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert names == {
        "trio_roles",
        "trio_ask",
        "trio_reply",
        "trio_dispatch",
        "trio_review",
        "trio_status",
        "trio_cleanup",
    }

    roles_data = mcp_call("trio_roles", repo_path=str(store.repo_root))
    assert set(roles_data["roles"]) >= {"strategist", "architect", "reviewer", "coder"}

    err = mcp_call("trio_status", conv_id="conv_does_not_exist", repo_path=str(store.repo_root))
    assert err["ok"] is False and err["error_code"] == "not_found"

    with patch("trio_mcp.relay.get_adapter", return_value=FakeAdapter("agy", response="MCP_OK")):
        asked = mcp_call("trio_ask", prompt="hi", repo_path=str(store.repo_root))
    assert asked["ok"] is True and asked["response"] == "MCP_OK"

    listed = mcp_call("trio_status", repo_path=str(store.repo_root))
    assert len(listed["conversations"]) == 1
    assert "last_response" not in listed["conversations"][0]
    detail = mcp_call("trio_status", conv_id=asked["conv_id"], repo_path=str(store.repo_root))
    assert detail["last_response"] == "MCP_OK"


def test_cleanup_succeeds_after_worker_branch_merged_into_main(store):
    conv = relay.dispatch_peer(store, prompt="Edit", adapter_override=FakeAdapter(edit=commit_edit)).conversation
    blocked = relay.cleanup_worktree(store, conv.conv_id)
    assert not blocked["cleaned"] and blocked["ahead_commits"] == 1

    git(store.repo_root, "merge", "--ff-only", conv.branch_name)
    cleaned = relay.cleanup_worktree(store, conv.conv_id)
    assert cleaned["cleaned"] and cleaned["removed_worktree"] and cleaned["deleted_branch"]
    assert store.get_conversation(conv.conv_id).status == "cleaned"


