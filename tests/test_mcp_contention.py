"""A contested MCP operation must return before its blocker finishes."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import pytest

from tests.test_trio import FakeAdapter, detached_worker, isolated_home, mcp_call, store
from trio_mcp import relay, worker
from trio_mcp.store import StoreBusyError, TrioStore


def test_mcp_reads_and_launches_report_busy_without_queuing_work(store, detached_worker):
    store.init_workspace()
    repo = str(store.repo_root)
    with ThreadPoolExecutor() as pool, closing(sqlite3.connect(store.db_path)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        for ids in ("unknown", [f"missing_{i}" for i in range(30)]):
            status = pool.submit(mcp_call, "trio_status", conv_id=ids, repo_path=repo)
            assert status.result(timeout=2)["error_code"] == "busy"
        writer.rollback()
        writer.execute("BEGIN IMMEDIATE")
        ask = pool.submit(mcp_call, "trio_ask", prompt="Check", repo_path=repo)
        assert ask.result(timeout=2)["error_code"] == "busy"
    assert not detached_worker and not store.list_conversations()
    assert mcp_call("trio_ask", prompt="Check", repo_path=repo)["status"] == "running"
    assert len(detached_worker) == 1


def test_busy_pid_handoff_still_returns_the_single_launched_job(store, detached_worker):
    with patch.object(TrioStore, "set_worker_pid", side_effect=StoreBusyError("busy")):
        receipt = mcp_call("trio_ask", prompt="Check", repo_path=str(store.repo_root))
    cid = receipt["conv_id"]
    assert receipt["status"] == "running" and list(detached_worker) == [cid]
    assert store.get_conversation(cid).pid is None

    def late_publication(_cwd):
        current = store.get_conversation(cid)
        store.set_worker_pid(cid, current.run_id, 123456)
        assert store.get_conversation(cid).pid == os.getpid()

    adapter = FakeAdapter(edit=late_publication)
    assert worker.run_background_job(store.repo_root, cid, detached_worker[cid], adapter) == 0
    assert len(adapter.calls) == 1 and store.get_conversation(cid).status == "done"


@pytest.mark.parametrize("ignored_only", [False, True])
def test_mcp_contention_never_partially_applies_files(store, detached_worker, ignored_only):
    repo = store.repo_root
    (repo / ".git/info/exclude").write_text("artifact.txt\n", encoding="utf-8")
    output = "artifact.txt" if ignored_only else "tracked.txt"
    adapter = FakeAdapter(edit=lambda cwd: (cwd / output).write_text("ready\n", encoding="utf-8"))
    conv = relay.dispatch_peer(store, prompt="Edit", adapter_override=adapter).conversation
    task = {"repo_path": str(repo), "conv_id": conv.conv_id}
    args = dict(task, include_ignored=[output]) if ignored_only else task
    with ThreadPoolExecutor() as pool:
        with store.worktree_lock():
            for tool, kwargs in (("trio_apply", args), ("trio_reply", dict(task, message="Continue"))):
                call = pool.submit(mcp_call, tool, **kwargs)
                assert call.result(timeout=2)["error_code"] == "busy"
        # An existing reader permits BEGIN IMMEDIATE but would prevent its commit.
        with closing(sqlite3.connect(store.db_path)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM conversations").fetchall()
            assert pool.submit(mcp_call, "trio_apply", **args).result(timeout=4)["error_code"] == "busy"
    assert not detached_worker and not store.get_conversation(conv.conv_id).applied_at
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "baseline\n"
    assert not (repo / "artifact.txt").exists()
    assert mcp_call("trio_apply", **args)["status"] == "done"
    assert (repo / output).read_text(encoding="utf-8") == "ready\n"
