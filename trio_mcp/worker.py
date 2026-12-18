"""Detached background worker entrypoint for long-running peer tasks."""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from pathlib import Path

from trio_mcp.adapters.process import ORIGINAL_PYTHONPATH
from trio_mcp.housekeeping import start_auto_gc
from trio_mcp.delivery import needs_worktree_prep, prepare_dispatch_worktree, remove_preparing_worktree
from trio_mcp.runner import (
    execute_turn, sandbox_for,
    remove_worker_temp, finish_background_job, write_job_file,
)
from trio_mcp.store import IN_PROGRESS, TrioStore, reject_legacy_blocks, utc_now_iso


def run_background_job(repo_root: Path, conv_id: str, job_file: Path, adapter_override=None) -> int:
    store = conv = None
    payload = {}
    try:
        store = TrioStore(repo_root)
        conv = store.get_conversation(conv_id)
        reject_legacy_blocks(conv)
        job = json.loads(job_file.read_text(encoding="utf-8"))
        if not isinstance(job, dict):
            raise ValueError(f"Expected a job object in {job_file}")
        payload = job
        # Let the launcher publish the PID before preparation starts.
        deadline = time.monotonic() + 10
        while payload.get("await_launch") and conv.pid is None and conv.status in IN_PROGRESS:
            if time.monotonic() >= deadline:
                raise RuntimeError("Background launcher did not publish the worker PID.")
            time.sleep(0.01)
            conv = store.get_conversation(conv_id)
        mode = payload.get("mode", conv.mode)
        conv.run_id = payload["run_id"]
        conv.cwd = payload["cwd"]
        conv.harness = payload["harness"]
        conv.role = payload.get("role", conv.role)
        conv.model = payload.get("model", conv.model)
        conv.effort = payload.get("effort")
        conv.timeout_sec = payload.get("timeout_sec")
        if mode != "reply" and conv.original_prompt is None:
            conv.original_prompt = payload["prompt"]
        with store.write_transaction():
            latest = store.get_conversation(conv_id)
            if (
                latest.error_code == "cancelled" or latest.status not in IN_PROGRESS
                or latest.run_id != conv.run_id
            ):
                return 1
            conv.pid = os.getpid()
            conv.updated_at = utc_now_iso()
            store.save_conversation(conv)
        preparing = needs_worktree_prep(conv)
        if preparing:
            with store.worktree_lock():
                latest = store.get_conversation(conv_id)
                if latest.error_code == "cancelled" or latest.status not in IN_PROGRESS or latest.run_id != conv.run_id:
                    return 1
                prepare_dispatch_worktree(store, conv)
        with store.write_transaction():
            latest = store.get_conversation(conv_id)
            stopped = latest.error_code == "cancelled" or latest.status not in IN_PROGRESS or latest.run_id != conv.run_id
            if not stopped:
                conv.status = "running"
                conv.pid = os.getpid()
                conv.updated_at = utc_now_iso()
                conv.last_summary = f"Running in background ({conv.harness})..."
                store.save_conversation(conv)
        if stopped:
            if preparing:
                remove_preparing_worktree(store, conv_id)
            return 1
        payload["status"] = "running"
        payload["cwd"] = conv.cwd
        write_job_file(job_file, payload)
        if mode == "dispatch" and adapter_override is None:
            start_auto_gc(store.repo_root)
        execute_turn(
            store, conv,
            prompt=payload["prompt"],
            run_id=conv.run_id,
            sandbox=sandbox_for(conv),
            mode=mode,
            session_id=payload.get("session_id"),
            adapter_override=adapter_override,
            worker=True,
        )
    except Exception as exc:
        traceback.print_exc()
        if conv is None:
            return 1
        conv.status = "failed"
        conv.error = str(exc)
        conv.last_summary = f"Background worker error: {exc}"[:300]
        conv.last_response = ""
        conv.updated_at = utc_now_iso()
        if conv.mode == "review":
            conv.verdict = "UNKNOWN"
    finally:
        if conv is not None:
            remove_worker_temp(store, conv_id)
    with store.write_transaction():
        if store.get_conversation(conv_id).error_code == "cancelled":
            return 1
        try:
            store.write_response(conv)
        except OSError:
            traceback.print_exc()
        finish_background_job(store, conv, job_file, payload)
        store.save_conversation(conv)
    return 0 if conv.status == "done" else 1


def main(argv: list[str] | None = None) -> int:
    original = os.environ.pop(ORIGINAL_PYTHONPATH, None)
    if original is not None:
        python_path = json.loads(original)
        if python_path is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = python_path
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 3:
        sys.stderr.write("Usage: python -m trio_mcp.worker <repo_root> <conv_id> <job_json>\n")
        return 2
    repo_root = Path(args[0])
    conv_id = args[1]
    job_file = Path(args[2])
    return run_background_job(repo_root, conv_id, job_file)


if __name__ == "__main__":
    raise SystemExit(main())
