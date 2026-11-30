"""Minimal SQLite state store for trio-mcp conversations and review rounds."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ConversationRecord(BaseModel):
    conv_id: str
    harness: str
    role: str | None = None
    mode: str  # ask | dispatch | review
    remote_session_id: str | None = None
    cwd: str
    worktree_path: str | None = None
    branch_name: str | None = None
    effort: str | None = None
    model: str | None = None
    timeout_sec: int | None = None
    base_sha: str | None = None
    clean_context: bool = False
    turn_count: int = 1
    status: str = "active"  # running | active | failed | cleaned
    pid: int | None = None
    last_summary: str = ""
    last_response: str = ""
    diff_stat: str = ""
    diff_excerpt: str = ""
    error: str | None = None
    created_at: str
    updated_at: str


class TrioStore:
    """SQLite persistence under <repo>/.trio/state.db."""

    def __init__(self, repo_root: Path):
        self.repo_root = Path(repo_root).resolve()
        self.trio_dir = self.repo_root / ".trio"
        self.db_path = self.trio_dir / "state.db"
        self.logs_dir = self.trio_dir / "logs"
        self.worktrees_dir = self.trio_dir / "worktrees"
        self.scratch_ctx_dir = self.trio_dir / "scratch_ctx"
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        self.trio_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def init_workspace(self) -> None:
        self.trio_dir.mkdir(parents=True, exist_ok=True)
        try:
            with (self.trio_dir / ".gitignore").open("xb") as ignore_file:
                ignore_file.write(b"*\n")
        except FileExistsError:
            pass
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        self.scratch_ctx_dir.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.executescript(
                """
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS conversations (
                    conv_id TEXT PRIMARY KEY,
                    harness TEXT NOT NULL,
                    role TEXT,
                    mode TEXT NOT NULL,
                    remote_session_id TEXT,
                    cwd TEXT NOT NULL,
                    worktree_path TEXT,
                    branch_name TEXT,
                    effort TEXT,
                    model TEXT,
                    timeout_sec INTEGER,
                    base_sha TEXT,
                    clean_context INTEGER NOT NULL DEFAULT 0,
                    turn_count INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'active',
                    pid INTEGER,
                    last_summary TEXT NOT NULL DEFAULT '',
                    last_response TEXT NOT NULL DEFAULT '',
                    diff_stat TEXT NOT NULL DEFAULT '',
                    diff_excerpt TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS review_rounds (
                    review_key TEXT PRIMARY KEY,
                    revise_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                """
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversations)")}
            for name, kind in (
                ("effort", "TEXT"), ("model", "TEXT"), ("timeout_sec", "INTEGER"), ("base_sha", "TEXT")
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE conversations ADD COLUMN {name} {kind}")

            review_columns = {row["name"] for row in conn.execute("PRAGMA table_info(review_rounds)")}
            if "diff_hash" in review_columns:
                # Old content hashes cannot be mapped to a conversation or review root.
                conn.execute("ALTER TABLE review_rounds RENAME COLUMN diff_hash TO review_key")
        self._initialized = True

    def _ensure_initialized(self) -> None:
        if not self._initialized:
            self.init_workspace()

    def save_conversation(self, conv: ConversationRecord) -> None:
        self._ensure_initialized()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO conversations (
                    conv_id, harness, role, mode, remote_session_id, cwd,
                    worktree_path, branch_name, effort, model, timeout_sec, base_sha,
                    clean_context, turn_count,
                    status, pid, last_summary, last_response, diff_stat,
                    diff_excerpt, error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conv_id) DO UPDATE SET
                    harness=excluded.harness,
                    role=excluded.role,
                    mode=excluded.mode,
                    remote_session_id=excluded.remote_session_id,
                    cwd=excluded.cwd,
                    worktree_path=excluded.worktree_path,
                    branch_name=excluded.branch_name,
                    effort=excluded.effort,
                    model=excluded.model,
                    timeout_sec=excluded.timeout_sec,
                    base_sha=excluded.base_sha,
                    clean_context=excluded.clean_context,
                    turn_count=excluded.turn_count,
                    status=excluded.status,
                    pid=COALESCE(excluded.pid, conversations.pid),
                    last_summary=excluded.last_summary,
                    last_response=excluded.last_response,
                    diff_stat=excluded.diff_stat,
                    diff_excerpt=excluded.diff_excerpt,
                    error=excluded.error,
                    updated_at=excluded.updated_at
                """,
                (
                    conv.conv_id,
                    conv.harness,
                    conv.role,
                    conv.mode,
                    conv.remote_session_id,
                    conv.cwd,
                    conv.worktree_path,
                    conv.branch_name,
                    conv.effort,
                    conv.model,
                    conv.timeout_sec,
                    conv.base_sha,
                    1 if conv.clean_context else 0,
                    conv.turn_count,
                    conv.status,
                    conv.pid,
                    conv.last_summary,
                    conv.last_response,
                    conv.diff_stat,
                    conv.diff_excerpt,
                    conv.error,
                    conv.created_at,
                    conv.updated_at,
                ),
            )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> ConversationRecord:
        return ConversationRecord(
            conv_id=row["conv_id"],
            harness=row["harness"],
            role=row["role"],
            mode=row["mode"],
            remote_session_id=row["remote_session_id"],
            cwd=row["cwd"],
            worktree_path=row["worktree_path"],
            branch_name=row["branch_name"],
            effort=row["effort"],
            model=row["model"],
            timeout_sec=row["timeout_sec"],
            base_sha=row["base_sha"],
            clean_context=bool(row["clean_context"]),
            turn_count=row["turn_count"],
            status=row["status"],
            pid=row["pid"],
            last_summary=row["last_summary"],
            last_response=row["last_response"],
            diff_stat=row["diff_stat"],
            diff_excerpt=row["diff_excerpt"],
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get_conversation(self, conv_id: str) -> ConversationRecord:
        self._ensure_initialized()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM conversations WHERE conv_id = ?",
                (conv_id,),
            ).fetchone()
        if not row:
            raise KeyError(f"Unknown conversation ID: {conv_id}")
        return self._row_to_record(row)

    def list_conversations(self, limit: int = 20) -> list[ConversationRecord]:
        self._ensure_initialized()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM conversations ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def set_worker_pid(self, conv_id: str, pid: int) -> None:
        self._ensure_initialized()
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE conversations SET pid = ? WHERE conv_id = ?", (pid, conv_id))

    def fail_running_worker(self, conv_id: str, pid: int | None, error: str) -> None:
        self._ensure_initialized()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE conversations SET status = 'failed', error = ?, last_summary = ?, updated_at = ?
                WHERE conv_id = ? AND status = 'running' AND pid IS ?
                """,
                (error, error[:300], utc_now_iso(), conv_id, pid),
            )

    def record_review_outcome(self, review_key: str, verdict: str) -> int:
        """Increment revise_count on REVISE, reset on PASS, and return current revise_count."""
        self._ensure_initialized()
        increment = int(verdict.strip().upper() == "REVISE")
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                """
                INSERT INTO review_rounds (review_key, revise_count, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(review_key) DO UPDATE SET
                    revise_count=CASE WHEN excluded.revise_count = 1
                        THEN review_rounds.revise_count + 1 ELSE 0 END,
                    updated_at=excluded.updated_at
                RETURNING revise_count
                """,
                (review_key, increment, utc_now_iso()),
            ).fetchone()
        return int(row["revise_count"])

    def get_revise_count(self, review_key: str) -> int:
        self._ensure_initialized()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT revise_count FROM review_rounds WHERE review_key = ?",
                (review_key,),
            ).fetchone()
        return int(row["revise_count"]) if row else 0
