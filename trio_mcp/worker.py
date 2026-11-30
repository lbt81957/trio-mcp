"""Detached background worker entrypoint for long-running dispatch tasks."""

from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

from trio_mcp.relay import capture_git_diff, get_adapter
from trio_mcp.store import TrioStore, utc_now_iso


def run_background_job(repo_root: Path, conv_id: str, job_file: Path, adapter_override=None) -> int:
    store = conv = None
    try:
        store = TrioStore(repo_root)
        conv = store.get_conversation(conv_id)
        payload = json.loads(job_file.read_text(encoding="utf-8"))
        adapter = adapter_override or get_adapter(payload["harness"])
        target_cwd = Path(payload["cwd"])
        if not target_cwd.is_dir():
            raise RuntimeError(f"Working directory for {conv_id} no longer exists: {target_cwd}")

        turn = adapter.run_turn(
            prompt=payload["prompt"],
            cwd=target_cwd,
            sandbox="workspace-write",
            session_id=None,
            model=payload.get("model"),
            effort=payload.get("effort"),
            logs_dir=store.logs_dir,
            run_id=payload["run_id"],
            timeout_sec=int(payload.get("timeout_sec", 600)),
        )
        diff_stat, diff_excerpt = ("", "")
        if conv.worktree_path:
            diff_stat, diff_excerpt = capture_git_diff(target_cwd, conv.base_sha or "HEAD")

        conv.remote_session_id = turn.session_id
        conv.status = "active" if turn.ok else "failed"
        conv.last_summary = (turn.response_text or turn.raw_error or "")[:300]
        conv.last_response = turn.response_text
        conv.diff_stat = diff_stat
        conv.diff_excerpt = diff_excerpt
        conv.error = turn.raw_error
        conv.updated_at = utc_now_iso()
        store.save_conversation(conv)
        return 0 if turn.ok else 1
    except Exception as exc:
        traceback.print_exc()
        if store is not None:
            try:
                if conv is None:
                    conv = store.get_conversation(conv_id)
                conv.status = "failed"
                conv.error = str(exc)
                conv.last_summary = f"Background worker error: {exc}"[:300]
                conv.updated_at = utc_now_iso()
                store.save_conversation(conv)
            except Exception:
                traceback.print_exc()
        return 1


def main(argv: list[str] | None = None) -> int:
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
