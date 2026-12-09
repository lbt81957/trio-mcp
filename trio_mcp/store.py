"""Minimal SQLite state store for trio-mcp conversations and review rounds."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, computed_field


IN_PROGRESS = {"queued", "running"}
ConversationStatus = Literal["queued", "running", "done", "failed", "timeout"]
_INITIALIZED_DBS: dict[Path, tuple[int, int, int]] = {}
# An in-place overwrite can preserve both file identity and creation time on Windows.
_INITIALIZED_DB_CONTENTS: dict[Path, tuple[int, int]] = {}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class AcceptanceResult(BaseModel):
    cmd: str | list[str]
    exit_code: int
    tail: str


_DISPATCH_FIELDS = {
    "snapshot", "snapshot_sha", "snapshot_overlay_hash", "snapshot_skipped_paths", "write_set", "write_mode",
    "changed_paths", "block_paths", "pending_ignored_paths", "write_set_violations", "warnings", "acceptance",
    "extra_read_dirs", "diff_status",
}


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
    status: ConversationStatus = "done"
    cleaned: bool = False
    pid: int | None = None
    run_id: str | None = None
    original_prompt: str | None = Field(default=None, exclude=True, repr=False)
    review_key: str | None = Field(default=None, exclude=True)
    retry_of: str | None = None
    allow_unsandboxed_write: bool = Field(default=False, exclude=True)
    snapshot: Literal["head", "working"] | None = None
    snapshot_sha: str | None = None
    snapshot_overlay_hash: str | None = None
    snapshot_skipped_paths: list[str] = Field(default_factory=list)
    write_set: list[str] | None = None
    write_mode: Literal["direct", "blocks"] = "direct"
    extra_read_dirs: list[str] = Field(default_factory=list)
    changed_paths: list[str] = Field(default_factory=list)
    block_paths: list[str] = Field(default_factory=list)
    pending_ignored_paths: list[str] = Field(default_factory=list, repr=False)
    write_set_violations: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    accept_cmd: str | list[str] | None = Field(default=None, exclude=True)
    acceptance: AcceptanceResult | None = None
    last_summary: str = ""
    last_response: str = ""
    diff_stat: str = ""
    diff_excerpt: str = ""
    diff_status: Literal["unknown", "clean", "changed"] = "unknown"
    applied_at: str | None = None
    applied_patch_hash: str | None = None
    error: str | None = None
    error_code: str | None = None
    verdict: str | None = None
    revise_count: int = 0
    escalation_advisory: str | None = None
    created_at: str
    updated_at: str

    @computed_field
    @property
    def resumable(self) -> bool:
        return bool(
            self.remote_session_id and not self.cleaned
            and self.status not in IN_PROGRESS and Path(self.cwd).is_dir()
        )


class TrioStore:
    """SQLite persistence under <repo>/.trio/state.db."""

    def __init__(self, repo_root: Path, *, read_only: bool = False):
        self.repo_root = Path(repo_root).resolve()
        self.trio_dir = self.repo_root / ".trio"
        self.db_path = self.trio_dir / "state.db"
        self.logs_dir = self.trio_dir / "logs"
        self.worktrees_dir = self.trio_dir / "worktrees"
        self.scratch_ctx_dir = self.trio_dir / "scratch_ctx"
        self.responses_dir = self.trio_dir / "responses"
        self.tmp_dir = self.trio_dir / "tmp"
        self.read_only = read_only
        self._initialized = False
        self._transaction: ContextVar[sqlite3.Connection | None] = ContextVar("store_transaction", default=None)

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            raise RuntimeError("Cannot modify the state through a read-only store.")
        self.trio_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def write_transaction(self):
        """Exclude new runs while modifying artifacts referenced by the store."""
        if self._transaction.get() is not None:
            yield
            return
        self._ensure_initialized()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            token = self._transaction.set(conn)
            try:
                yield
            finally:
                self._transaction.reset(token)

    @contextmanager
    def _write_connection(self):
        if (transaction := self._transaction.get()) is not None:
            yield transaction
            return
        self._ensure_initialized()
        with closing(self._connect()) as conn, conn:
            yield conn

    @contextmanager
    def _read_connection(self):
        if (transaction := self._transaction.get()) is not None:
            yield transaction
            return
        if not self.read_only:
            self._ensure_initialized()
            with closing(self._connect()) as conn:
                yield conn
            return

        if not self.db_path.is_file():
            yield None
            return

        uri = self.db_path.as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
                # Set this before the first access so SQLite never creates a shared WAL index.
                conn.execute("PRAGMA locking_mode=EXCLUSIVE")
                try:
                    table = self._readable_state_table(conn)
                except sqlite3.OperationalError as exc:
                    if (exc.sqlite_errorcode & 0xFF) not in {sqlite3.SQLITE_IOERR, sqlite3.SQLITE_READONLY}:
                        raise
                else:
                    yield conn if table else None
                    return

            # A checkpointed legacy WAL can be read without creating sidecars.
            for suffix in ("-wal", "-journal"):
                sidecar = self.db_path.with_name(self.db_path.name + suffix)
                try:
                    pending = sidecar.stat().st_size > 0
                except FileNotFoundError:
                    continue
                if pending:
                    raise RuntimeError("SQLite state still needs recovery or checkpointing. Retry after the writer closes.")
            with closing(sqlite3.connect(uri + "&immutable=1", uri=True, timeout=5.0)) as conn:
                yield conn if self._readable_state_table(conn) else None
        except sqlite3.Error as exc:
            raise RuntimeError(f"Could not read trio state: {exc}") from exc

    @staticmethod
    def _readable_state_table(conn: sqlite3.Connection) -> bool:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversations'").fetchone() is not None

    def init_workspace(self) -> None:
        if self.read_only:
            raise RuntimeError("Cannot initialize a read-only store.")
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
            # Rollback journaling allows status readers to take a snapshot without WAL sidecars.
            conn.execute("PRAGMA journal_mode=DELETE")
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
                    status TEXT NOT NULL DEFAULT 'done',
                    pid INTEGER,
                    run_id TEXT,
                    last_summary TEXT NOT NULL DEFAULT '',
                    last_response TEXT NOT NULL DEFAULT '',
                    diff_stat TEXT NOT NULL DEFAULT '',
                    diff_excerpt TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    verdict TEXT,
                    revise_count INTEGER NOT NULL DEFAULT 0,
                    escalation_advisory TEXT,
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
                ("effort", "TEXT"), ("model", "TEXT"), ("timeout_sec", "INTEGER"), ("base_sha", "TEXT"),
                ("run_id", "TEXT"), ("verdict", "TEXT"), ("revise_count", "INTEGER NOT NULL DEFAULT 0"),
                ("escalation_advisory", "TEXT"),
                ("original_prompt", "TEXT"), ("review_key", "TEXT"), ("retry_of", "TEXT"),
                ("cleaned", "INTEGER NOT NULL DEFAULT 0"),
                ("allow_unsandboxed_write", "INTEGER NOT NULL DEFAULT 0"),
                ("dispatch_details", "TEXT"),
                ("error_code", "TEXT"), ("applied_at", "TEXT"), ("applied_patch_hash", "TEXT"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE conversations ADD COLUMN {name} {kind}")

            review_columns = {row["name"] for row in conn.execute("PRAGMA table_info(review_rounds)")}
            if "diff_hash" in review_columns:
                # Old content hashes cannot be mapped to a conversation or review root.
                conn.execute("ALTER TABLE review_rounds RENAME COLUMN diff_hash TO review_key")
        stat = self.db_path.stat()
        _INITIALIZED_DBS[self.db_path] = (stat.st_dev, stat.st_ino, stat.st_ctime_ns)
        _INITIALIZED_DB_CONTENTS[self.db_path] = (stat.st_mtime_ns, stat.st_size)
        self._initialized = True

    def _ensure_initialized(self) -> None:
        if not self._initialized:
            try:
                stat = self.db_path.stat()
            except FileNotFoundError:
                pass
            else:
                if (
                    (stat.st_dev, stat.st_ino, stat.st_ctime_ns) == _INITIALIZED_DBS.get(self.db_path)
                    and (stat.st_mtime_ns, stat.st_size) == _INITIALIZED_DB_CONTENTS.get(self.db_path)
                    and (self.trio_dir / ".gitignore").is_file()
                    and self.logs_dir.is_dir()
                ):
                    self._initialized = True
                    return
            self.init_workspace()

    def save_conversation(self, conv: ConversationRecord, *, start_reply: bool = False) -> None:
        with self._write_connection() as conn:
            result = conn.execute(
                """
                INSERT INTO conversations (
                    conv_id, harness, role, mode, remote_session_id, cwd,
                    worktree_path, branch_name, effort, model, timeout_sec, base_sha,
                    clean_context, turn_count,
                    status, pid, run_id, last_summary, last_response, diff_stat,
                    diff_excerpt, error, verdict, revise_count, escalation_advisory, created_at, updated_at,
                    original_prompt, review_key, retry_of, cleaned, allow_unsandboxed_write, dispatch_details, error_code,
                    applied_at, applied_patch_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    pid=CASE WHEN excluded.run_id IS NOT conversations.run_id THEN excluded.pid
                        ELSE COALESCE(excluded.pid, conversations.pid) END,
                    run_id=excluded.run_id,
                    last_summary=excluded.last_summary,
                    last_response=excluded.last_response,
                    diff_stat=excluded.diff_stat,
                    diff_excerpt=excluded.diff_excerpt,
                    error=excluded.error,
                    error_code=excluded.error_code,
                    verdict=excluded.verdict,
                    revise_count=excluded.revise_count,
                    escalation_advisory=excluded.escalation_advisory,
                    updated_at=excluded.updated_at,
                    original_prompt=excluded.original_prompt,
                    review_key=excluded.review_key,
                    retry_of=excluded.retry_of,
                    cleaned=excluded.cleaned,
                    allow_unsandboxed_write=excluded.allow_unsandboxed_write,
                    dispatch_details=excluded.dispatch_details,
                    applied_at=excluded.applied_at,
                    applied_patch_hash=excluded.applied_patch_hash
                WHERE NOT ? OR (conversations.status NOT IN ('queued', 'running', 'cleaned')
                    AND NOT conversations.cleaned AND conversations.turn_count = excluded.turn_count)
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
                    conv.run_id,
                    conv.last_summary,
                    conv.last_response,
                    conv.diff_stat,
                    conv.diff_excerpt,
                    conv.error,
                    conv.verdict,
                    conv.revise_count,
                    conv.escalation_advisory,
                    conv.created_at,
                    conv.updated_at,
                    conv.original_prompt,
                    conv.review_key,
                    conv.retry_of,
                    conv.cleaned,
                    conv.allow_unsandboxed_write,
                    json.dumps({**conv.model_dump(include=_DISPATCH_FIELDS), "accept_cmd": conv.accept_cmd})
                    if conv.mode == "dispatch" else None,
                    conv.error_code,
                    conv.applied_at,
                    conv.applied_patch_hash,
                    start_reply,
                ),
            )
            if result.rowcount == 0:
                raise RuntimeError(f"Conversation {conv.conv_id} changed before the reply could start; check status first.")

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> ConversationRecord:
        row = dict(row)
        status = {"active": "done", "cleaned": "done"}.get(row["status"], row["status"])
        if status == "failed" and "[trio-mcp] Process timed out after " in (row["error"] or ""):
            status = "timeout"
        return ConversationRecord(
            conv_id=row["conv_id"],
            harness=row["harness"],
            role=row["role"],
            mode=row["mode"],
            remote_session_id=row["remote_session_id"],
            cwd=row["cwd"],
            worktree_path=row["worktree_path"],
            branch_name=row["branch_name"],
            effort=row.get("effort"),
            model=row.get("model"),
            timeout_sec=row.get("timeout_sec"),
            base_sha=row.get("base_sha"),
            applied_at=row.get("applied_at"),
            applied_patch_hash=row.get("applied_patch_hash"),
            clean_context=bool(row["clean_context"]),
            turn_count=row["turn_count"],
            status=status,
            cleaned=bool(row.get("cleaned")) or row["status"] == "cleaned",
            pid=row["pid"],
            run_id=row.get("run_id"),
            original_prompt=row.get("original_prompt"),
            review_key=row.get("review_key"),
            retry_of=row.get("retry_of"),
            allow_unsandboxed_write=bool(row.get("allow_unsandboxed_write")),
            last_summary=row["last_summary"],
            last_response=row["last_response"],
            diff_stat=row["diff_stat"],
            diff_excerpt=row["diff_excerpt"],
            error=row["error"],
            error_code=row.get("error_code"),
            verdict=row.get("verdict"),
            revise_count=row.get("revise_count", 0),
            escalation_advisory=row.get("escalation_advisory"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            **json.loads(row.get("dispatch_details") or "{}"),
        )

    def get_conversation(self, conv_id: str) -> ConversationRecord:
        with self._read_connection() as conn:
            row = conn.execute("SELECT * FROM conversations WHERE conv_id = ?", (conv_id,)).fetchone() if conn else None
        if not row:
            raise KeyError(f"Unknown conversation ID: {conv_id}")
        return self._row_to_record(row)

    def list_conversations(self, limit: int = 20) -> list[ConversationRecord]:
        with self._read_connection() as conn:
            if conn is None:
                return []
            rows = conn.execute(
                "SELECT * FROM conversations ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def active_runs_at(self, cwd: str) -> list[ConversationRecord]:
        with self._read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM conversations WHERE cwd = ? AND status IN ('queued', 'running')",
                (cwd,),
            ).fetchall() if conn else []
        return [self._row_to_record(row) for row in rows]

    def conversations_at_worktree(self, path: str) -> list[ConversationRecord]:
        with self._read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM conversations WHERE worktree_path = ? OR cwd = ?", (path, path),
            ).fetchall() if conn else []
        return [self._row_to_record(row) for row in rows]

    def delete_conversations(self, conv_ids: list[str]) -> None:
        with self._write_connection() as conn:
            conn.executemany("DELETE FROM conversations WHERE conv_id = ?", ((conv_id,) for conv_id in conv_ids))

    def vacuum(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute("VACUUM")

    def set_worker_pid(self, conv_id: str, run_id: str, pid: int) -> None:
        self._ensure_initialized()
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE conversations SET pid = ? WHERE conv_id = ? AND run_id = ?", (pid, conv_id, run_id))

    def fail_running_worker(self, conv_id: str, pid: int | None, error: str) -> bool:
        with self._write_connection() as conn:
            result = conn.execute(
                """
                UPDATE conversations SET status = 'failed', error = ?, last_summary = ?, updated_at = ?,
                    verdict = CASE WHEN mode = 'review' THEN 'UNKNOWN' ELSE verdict END
                WHERE conv_id = ? AND status IN ('queued', 'running') AND pid IS ?
                """,
                (error, error[:300], utc_now_iso(), conv_id, pid),
            )
            return result.rowcount == 1

    def response_path(self, conv_id: str) -> Path:
        return self.responses_dir / f"{conv_id}.md"

    def write_response(self, conv: ConversationRecord) -> None:
        if self.read_only:
            raise RuntimeError("Cannot write a response through a read-only store.")
        path = self.response_path(conv.conv_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(conv.last_response, encoding="utf-8", newline="")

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
