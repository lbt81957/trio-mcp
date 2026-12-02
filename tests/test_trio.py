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
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from trio_mcp import cli, relay, worker
from trio_mcp.adapters import agy, claude, codex
from trio_mcp.adapters.base import AdapterHealth, TurnResult
from trio_mcp.adapters.process import ProcessResult, build_clean_env, resolve_cli_command, run_cli_subprocess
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
        if conv.status not in {"queued", "running"}:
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
    assert result.conversation.timeout_sec == 600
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
    assert conv.status == "done"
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
    reviewer.response = "Verdict: PASS"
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
    assert store.get_conversation("wrk_good").status == "done"

    # Spawn a short-lived process, wait for it to exit, then verify orphan detection marks it failed.
    dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_proc.wait(timeout=10)
    save_running(store, "wrk_orphan", pid=dead_proc.pid)
    refreshed = relay.refresh_worker_status(store, store.get_conversation("wrk_orphan"))
    assert refreshed.status == "failed"
    assert "orphaned" in (refreshed.error or "").lower()


@pytest.fixture
def detached_worker(monkeypatch):
    jobs = {}

    def launch(argv, **kwargs):
        assert argv[:4] == [sys.executable, "-P", "-m", "trio_mcp.worker"]
        if os.name == "nt":
            assert kwargs["creationflags"] == subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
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
    monkeypatch.setattr(relay, "subprocess", subprocess_stub)
    return jobs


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


def test_background_review_persists_verdict_and_revision_count(store, detached_worker):
    target = relay.dispatch_peer(store, prompt="Edit", adapter_override=FakeAdapter(edit=commit_edit)).conversation
    for verdict, count in (("REVISE", 1), ("REVISE", 2), ("PASS", 0)):
        adapter = FakeAdapter(response=f"Verdict: **{verdict}**")
        launched = relay.review_diff(store, target_conv_id=target.conv_id, background=True).conversation
        assert launched.status == "queued" and launched.verdict is None
        job = detached_worker[launched.conv_id]
        assert worker.run_background_job(store.repo_root, launched.conv_id, job, adapter_override=adapter) == 0
        done = store.get_conversation(launched.conv_id)
        assert (done.status, done.verdict, done.revise_count, done.last_response) == (
            "done", verdict, count, adapter.response,
        )
        assert bool(done.escalation_advisory) == (count == 2)
        assert "+committed worker edit" in done.diff_excerpt
        assert adapter.calls[0]["sandbox"] == "read-only"
    assert store.get_revise_count(target.conv_id) == 0


def test_status_waits_for_completion_and_tails_latest_log(store, detached_worker, monkeypatch):
    repo_path = str(store.repo_root)
    asked = mcp_call("trio_ask", prompt="Read this", repo_path=repo_path, background=True, timeout_sec=420)
    assert (asked["ok"], asked["status"], asked["pid"]) == (True, "queued", os.getpid())
    conv_id = asked["conv_id"]
    job = detached_worker[conv_id]
    clock = 0
    lines = [f"line {i}\n" for i in range(20)]

    def write_logs(cwd):
        run_id = store.get_conversation(conv_id).run_id
        (store.logs_dir / f"{run_id}.stdout.log").write_text("".join(lines), encoding="utf-8")
        (store.logs_dir / f"{run_id}.stderr.log").touch()

    def sleep(seconds):
        nonlocal clock
        clock += seconds
        assert worker.run_background_job(
            store.repo_root, conv_id, job, adapter_override=FakeAdapter("agy", edit=write_logs)
        ) == 0

    monkeypatch.setattr(relay, "time", SimpleNamespace(monotonic=lambda: clock, sleep=sleep))
    status = mcp_call("trio_status", conv_id=conv_id, repo_path=repo_path, wait_sec=2, tail_lines=10)
    assert clock == 1
    assert status["status"] == "done"
    assert status["log_tail"].splitlines()[-1] == f'DONE {status["updated_at"]}'
    assert status["timeout_sec"] == 420


@pytest.mark.parametrize("requested,expected", [(-1, 0), (2, 2), (600, 600), (999, 600)])
def test_wait_for_conversation_bounds_elapsed_time(store, monkeypatch, requested, expected):
    conv = save_running(store, "wrk_wait")
    intervals = []
    monkeypatch.setattr(relay, "time", SimpleNamespace(monotonic=lambda: sum(intervals), sleep=intervals.append))
    assert relay.wait_for_conversation(store, conv.conv_id, requested).status == "running"
    assert intervals == [1] * expected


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
            "--tools", "Read,Grep,Glob", "--allowedTools", "Read,Grep,Glob", "--effort", "high",
        ],
    )


def test_process_timeout_and_missing_cwd(tmp_path):
    missing = run_cli_subprocess(argv=[sys.executable, "-c", "pass"], cwd=tmp_path / "nope", timeout_sec=5)
    assert missing.returncode == -1
    assert not missing.timed_out
    assert "does not exist" in missing.stderr

    timed_out = run_cli_subprocess(
        argv=[sys.executable, "-c", "import time; print('partial output', flush=True); time.sleep(10)"],
        cwd=tmp_path,
        timeout_sec=1,
    )
    assert timed_out.returncode == -1
    assert timed_out.timed_out and timed_out.stdout.strip() == "partial output"
    assert "timed out" in timed_out.stderr.lower()


def test_mcp_server_tools_and_structured_errors(store):
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert names == {
        "trio_roles",
        "trio_ask",
        "trio_reply",
        "trio_retry",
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


@pytest.mark.parametrize("final,verdict", [("REVISE\nConcrete issue.", "REVISE"), ("Findings\nPASS later.", "UNKNOWN")])
def test_review_uses_only_final_codex_message(store, final, verdict):
    (store.repo_root / "tracked.txt").write_text("edited\n", encoding="utf-8")
    stdout = "\n".join(
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": message}})
        for message in ["PASS: I'll compare the changes.", final]
    )
    with (
        patch.object(codex, "resolve_cli_command", return_value=(["codex"], "codex")),
        patch.object(codex, "run_cli_subprocess", return_value=ProcessResult(0, stdout, "", 0)) as run,
    ):
        result = mcp_call("trio_review", repo_path=str(store.repo_root))
    assert (result["verdict"], result["response"]) == (verdict, final)
    assert run.call_args.kwargs["stdin_text"].endswith(
        "End your FINAL message with a first line of exactly PASS or REVISE."
    )
    saved = store.get_conversation(result["conv_id"])
    assert saved.verdict == verdict
    assert store.response_path(saved.conv_id).read_text(encoding="utf-8") == final


@pytest.mark.parametrize("status,verdict", [("SUCCESS", "REVISE"), ("ERROR", "UNKNOWN")])
def test_agy_review_uses_the_final_response_step(store, status, verdict):
    (store.repo_root / "tracked.txt").write_text("edited\n", encoding="utf-8")
    events = [
        {"event": "step_update", "step_update": {
            "step_type": "agent_response", "step_index": index, "text_delta": message,
        }}
        for index, message in enumerate(["PASS: I'll compare.", "REVISE\nConcrete issue."])
    ]
    events.append({"event": "result", "result": {
        "status": status, "response": "PASS: I'll compare.\n\nREVISE\nConcrete issue.",
    }})
    stdout = "\n".join(json.dumps(event) for event in events)
    with (
        patch.object(agy, "_find_agy_binary", return_value="agy"),
        patch.object(agy, "run_cli_subprocess", return_value=ProcessResult(0, stdout, "", 0)),
    ):
        result = relay.review_diff(store, to="agy")
    assert result.verdict == verdict


def test_unknown_review_preserves_prior_revisions_and_empty_diff_has_no_verdict(store):
    key = f"{store.repo_root}:HEAD"
    store.record_review_outcome(key, "REVISE")
    empty = relay.review_diff(store, adapter_override=FakeAdapter())
    assert (empty.verdict, empty.revise_count) == ("UNKNOWN", 1)
    (store.repo_root / "tracked.txt").write_text("edited\n", encoding="utf-8")
    unknown = relay.review_diff(store, adapter_override=FakeAdapter(response="Cannot verify."))
    assert (unknown.verdict, unknown.revise_count) == ("UNKNOWN", 1)
    assert store.get_revise_count(key) == 1


def test_role_timeouts_on_normal_entry_points(store):
    adapter = FakeAdapter()
    (store.repo_root / "tracked.txt").write_text("edited\n", encoding="utf-8")
    relay.ask_peer(store, prompt="Strategize", adapter_override=adapter)
    relay.ask_peer(store, prompt="Design", role="architect", adapter_override=adapter)
    relay.dispatch_peer(store, prompt="Build", use_worktree=False, adapter_override=adapter)
    relay.review_diff(store, adapter_override=adapter)
    assert [call["timeout_sec"] for call in adapter.calls] == [600, 1800, 1800, 1800]
    (store.trio_dir / "roles.toml").write_text("[roles.reviewer]\ntimeout_sec = 72\n", encoding="utf-8")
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
    binary = "_find_agy_binary" if module is agy else "resolve_cli_command"
    with (
        patch.object(module, binary, return_value="agy" if module is agy else (["cli"], "cli")),
        patch.object(module, "run_cli_subprocess", return_value=ProcessResult(-1, stdout, "", 1, timed_out=True)),
    ):
        out = relay.ask_peer(store, prompt="Original", timeout_sec=1, adapter_override=adapter_type())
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
            first = relay.ask_peer(store, prompt="First prompt", role="architect", adapter_override=failed_adapter)
        elif mode == "dispatch":
            first = relay.dispatch_peer(store, prompt="First prompt", adapter_override=failed_adapter)
        else:
            (store.repo_root / "tracked.txt").write_text("edited\n", encoding="utf-8")
            first = relay.review_diff(store, focus="First prompt", adapter_override=failed_adapter)

    original = first.conversation
    adapter = FakeAdapter(response="REVISE\nNew finding")
    with patch("trio_mcp.relay.get_adapter", return_value=adapter):
        retry = mcp_call(
            "trio_retry", conv_id=original.conv_id, repo_path=str(store.repo_root),
            **({} if background else {"background": False, "timeout_sec": 90}),
        )
    assert retry["conv_id"] != original.conv_id
    assert (retry["retry_of"], retry["mode"], retry["role"], retry["cwd"]) == (
        original.conv_id, mode, original.role, original.cwd,
    )
    if background:
        assert retry["status"] == "queued"
        with pytest.raises(RuntimeError, match="still running in this worktree"):
            relay.cleanup_worktree(store, original.conv_id)
        job = detached_worker[retry["conv_id"]]
        assert worker.run_background_job(store.repo_root, retry["conv_id"], job, adapter_override=adapter) == 0
    call = adapter.calls[0]
    assert call["session_id"] is None and str(call["cwd"]) == original.cwd
    assert call["timeout_sec"] == (original.timeout_sec if background else 90)
    assert "First prompt" in call["prompt"]
    assert call["sandbox"] == ("workspace-write" if mode == "dispatch" else "read-only")
    done = store.get_conversation(retry["conv_id"])
    assert done.status == "done" and done.retry_of == original.conv_id
    if mode == "review":
        assert done.verdict == "REVISE" and done.revise_count == 1
    assert store.get_conversation(original.conv_id).error == "Original failure"
    rejected = mcp_call("trio_retry", conv_id=done.conv_id, repo_path=str(store.repo_root))
    assert rejected["error_code"] == "invalid_argument"


def test_status_returns_compact_rows_and_optional_full_response_and_diff(store):
    text = "REVISE\n" + "x" * 400
    (store.repo_root / "tracked.txt").write_text("edited\n", encoding="utf-8")
    review = relay.review_diff(store, adapter_override=FakeAdapter(response=text)).conversation
    args = {"repo_path": str(store.repo_root), "conv_id": review.conv_id}
    detail = mcp_call("trio_status", **args)
    assert detail["last_response"] == text[:300] and detail["resumable"] is True
    assert "diff_stat" not in detail and "diff_excerpt" not in detail
    assert Path(detail["response_path"]) == store.trio_dir / "responses" / f"{review.conv_id}.md"
    assert Path(detail["response_path"]).read_text(encoding="utf-8") == text
    full = mcp_call("trio_status", **args, full=True, include_diff=True)
    assert full["last_response"] == text and "+edited" in full["diff_excerpt"] and full["diff_stat"]
    listing = mcp_call("trio_status", repo_path=args["repo_path"], full=True, include_diff=True)
    assert listing["conversations"] == [{
        "conv_id": review.conv_id, "harness": "codex", "role": "reviewer", "mode": "review",
        "status": "done", "verdict": "REVISE", "updated_at": review.updated_at, "last_summary": text[:200],
    }]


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
    active = mcp_call("trio_status", conv_id="legacy_active", **args)
    assert active["status"] == "done" and active["resumable"]
    assert Path(active["response_path"]).read_text(encoding="utf-8") == "old output"
    cleaned = mcp_call("trio_status", conv_id="legacy_cleaned", **args)
    assert cleaned["status"] == "done" and not cleaned["resumable"]
    assert mcp_call("trio_status", conv_id="legacy_timeout", **args)["status"] == "timeout"


@pytest.mark.parametrize("status", ["done", "failed", "timeout"])
def test_worker_updates_job_log_and_cleans_temp(store, detached_worker, status):
    conv = relay.dispatch_peer(store, prompt="Build", background=True, use_worktree=False).conversation
    job = detached_worker[conv.conv_id]
    detail = mcp_call("trio_status", conv_id=conv.conv_id, repo_path=str(store.repo_root))
    assert detail["status"] == "queued" and not detail["resumable"]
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
    with patch.object(relay.shutil, "rmtree", side_effect=PermissionError("locked")):
        result = relay.dispatch_peer(store, prompt="Build", use_worktree=False, adapter_override=FakeAdapter())
    assert result.conversation.status == "done"
    assert "Could not remove worker temporary directory" in caplog.text and "locked" in caplog.text


def test_detached_worker_passes_temp_to_the_cli_and_publishes_completion(store, tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "stub_codex.py"
    stub.write_text(
        "import json, os, pathlib\n"
        "temp = pathlib.Path(os.environ['TEMP'])\n"
        "(temp / 'stub-scratch').touch()\n"
        "text = json.dumps([os.environ[k] for k in ('TMP', 'TEMP', 'TMPDIR')])\n"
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

    launch = relay.dispatch_peer(store, prompt="Run the stub", background=True, use_worktree=False).conversation
    conv = wait_for_worker(store, launch.conv_id)
    assert conv.status == "done", conv.error
    temp = store.tmp_dir / conv.conv_id
    assert json.loads(conv.last_response) == [str(temp)] * 3
    assert not temp.exists()
    assert store.response_path(conv.conv_id).read_text(encoding="utf-8") == conv.last_response
    log = store.logs_dir / f"{conv.conv_id}.worker.log"
    assert log.read_text(encoding="utf-8").splitlines()[-1] == f"DONE {conv.updated_at}"


def test_retry_can_recover_a_legacy_background_prompt(store):
    conv = save_running(store, "wrk_legacy")
    store.fail_running_worker(conv.conv_id, None, "failed")
    job = store.logs_dir / f"{conv.conv_id}.job.json"
    job.write_text(json.dumps({"prompt": "Recover me"}), encoding="utf-8")
    adapter = FakeAdapter()
    retry = relay.retry_peer(store, conv_id=conv.conv_id, background=False, adapter_override=adapter)
    assert retry.conversation.retry_of == conv.conv_id
    assert adapter.calls[0]["prompt"] == "Recover me"


def test_mcp_windows_write_opt_in_per_call_and_per_harness(store, isolated_home):
    args = {"repo_path": str(store.repo_root), "prompt": "Build", "background": False, "worktree": False}
    adapter = FakeAdapter("agy")
    with patch.object(relay.os, "name", "nt"), patch("trio_mcp.relay.get_adapter", return_value=adapter):
        assert mcp_call("trio_dispatch", **args, to="agy")["error_code"] == "permission_denied"
        assert mcp_call("trio_dispatch", **args, to="agy", allow_unsandboxed_write=True)["ok"]
        settings = '[harnesses.agy]\nallow_unsandboxed_write = true\n'
        global_config = isolated_home / ".trio-mcp"
        global_config.mkdir()
        (global_config / "roles.toml").write_text(settings, encoding="utf-8")
        assert mcp_call("trio_dispatch", **args, to="agy")["error_code"] == "permission_denied"
        (store.trio_dir / "roles.toml").write_text(settings, encoding="utf-8")
        assert mcp_call("trio_dispatch", **args, to="agy")["ok"]
        assert mcp_call("trio_dispatch", **args, to="claude")["error_code"] == "permission_denied"
    assert [call["sandbox"] for call in adapter.calls] == ["workspace-write", "workspace-write"]


@pytest.mark.parametrize("background", [False, True])
def test_repository_context_is_prepended_to_ask_dispatch_and_review(store, detached_worker, background):
    store.init_workspace()
    (store.trio_dir / "context.md").write_text("Repository-specific instructions.", encoding="utf-8")
    (store.repo_root / "tracked.txt").write_text("edited\n", encoding="utf-8")
    adapter = FakeAdapter(response="PASS")
    ask = relay.ask_peer(store, prompt="Ask text", background=background, adapter_override=adapter)
    dispatch = relay.dispatch_peer(store, prompt="Dispatch text", background=background, adapter_override=adapter)
    review = relay.review_diff(store, focus="Review text", background=background, adapter_override=adapter)
    if background:
        for run in (ask, dispatch, review):
            conv_id = run.conversation.conv_id
            assert worker.run_background_job(store.repo_root, conv_id, detached_worker[conv_id], adapter_override=adapter) == 0
    for call, request in zip(adapter.calls, ("Ask text", "Dispatch text", "Review text"), strict=True):
        assert call["prompt"].startswith("Repository context (auto-included)\n\nRepository-specific instructions.")
        assert request in call["prompt"]
    assert Path(ask.conversation.cwd).parent == store.scratch_ctx_dir
    assert Path(dispatch.conversation.cwd).parent == store.worktrees_dir


def test_cleanup_succeeds_after_worker_branch_merged_into_main(store):
    conv = relay.dispatch_peer(store, prompt="Edit", adapter_override=FakeAdapter(edit=commit_edit)).conversation
    blocked = relay.cleanup_worktree(store, conv.conv_id)
    assert not blocked["cleaned"] and blocked["ahead_commits"] == 1

    git(store.repo_root, "merge", "--ff-only", conv.branch_name)
    cleaned = relay.cleanup_worktree(store, conv.conv_id)
    assert cleaned["cleaned"] and cleaned["removed_worktree"] and cleaned["deleted_branch"]
    final = store.get_conversation(conv.conv_id)
    assert final.status == "done" and final.cleaned and not final.resumable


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


