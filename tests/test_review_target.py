import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from trio_mcp import cli, relay, review, workspace
from trio_mcp.mcp_server import mcp
from trio_mcp.store import ConversationRecord, TrioStore, utc_now_iso
from trio_mcp.workspace import git_run


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    git_run(tmp_path, "init", "-q")
    store = TrioStore(tmp_path)
    now = utc_now_iso()
    worker = ConversationRecord(
        conv_id="wrk_target", mode="dispatch", harness="codex", cwd=str(tmp_path),
        created_at=now, updated_at=now,
    )
    return store, worker


@pytest.mark.parametrize("status", ["queued", "running"])
def test_review_skips_unfinished_worker_before_scanning_any_input(checkout, status):
    store, worker = checkout
    store.save_conversation(worker.model_copy(update={"status": status, "snapshot": "working"}))
    repo = str(store.repo_root)
    with (
        patch.object(review, "capture_git_diff", side_effect=AssertionError("read the caller's diff")),
        patch.object(review, "review_files", side_effect=AssertionError("read files")),
        patch.object(relay, "run_conversation", side_effect=AssertionError("launched a review")),
    ):
        for targets in (worker.conv_id, ["other.txt", worker.conv_id]):
            args = dict(task="review", prompt="Check", targets=targets, repo_path=repo)
            response = asyncio.run(mcp.call_tool("trio_ask", args))
            data = json.loads(response.content[0].text)
            assert data["status"] == "failed" and status in data["error"]
        result = CliRunner().invoke(cli.app, ["review", "--target", worker.conv_id, "--file", "other.txt", "--repo", repo])
        assert result.exit_code == 1 and status in json.loads(result.stdout)["error"]
    assert len(store.list_conversations()) == 1


def test_review_requires_a_valid_dispatch_directory(checkout):
    store, worker = checkout
    broken = store.worktrees_dir / worker.conv_id
    broken.mkdir(parents=True)
    cases = [
        ({"mode": "ask"}, "dispatch"),
        ({"cleaned": True}, "cleaned"),
        ({"status": "failed", "snapshot": "head"}, "prepared"),
        ({"worktree_path": str(broken / "missing")}, "missing"),
        ({"worktree_path": str(broken)}, "Git root"),
    ]
    with patch.object(review, "capture_git_diff", side_effect=AssertionError("read a diff")):
        for fields, message in cases:
            store.save_conversation(worker.model_copy(update=fields))
            with pytest.raises((RuntimeError, ValueError), match=message):
                review.prepare_review(store, target_conv_id=worker.conv_id)


def test_review_allows_old_in_place_jobs_and_partial_worker_output(checkout):
    store, worker = checkout
    (store.repo_root / "caller.txt").write_text("caller only")
    store.save_conversation(worker)
    assert "caller only" in review.prepare_review(store, review=[worker.conv_id])[1]
    path = store.worktrees_dir / worker.conv_id
    path.mkdir(parents=True)
    git_run(path, "init", "-q")
    (path / "worker.txt").write_text("partial fix")
    for status in ("failed", "timeout"):
        store.save_conversation(worker.model_copy(update={"cwd": str(path), "worktree_path": str(path), "status": status}))
        _, prompt = review.prepare_review(store, target_conv_id=worker.conv_id)
        assert "partial fix" in prompt and "caller only" not in prompt


def test_review_stops_reading_at_budget_but_validates_every_path(checkout):
    store, _ = checkout
    (store.repo_root / "large.txt").write_text("x" * 70_000)
    (store.repo_root / "later.txt").write_text("not needed")
    with patch.object(workspace, "_review_text", wraps=workspace._review_text) as read:
        with pytest.raises(ValueError, match="inside"):
            review.prepare_review(store, review=["large.txt", "later.txt", "../outside"])
        read.assert_called_once_with(store.repo_root / "large.txt")
