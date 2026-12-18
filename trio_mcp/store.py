"""Minimal SQLite state store for trio-mcp conversations."""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, computed_field

from trio_mcp.config import ROLE_MODES, Harness, Peer
from trio_mcp.workspace import canonical_repo


IN_PROGRESS = {"queued", "running"}
# Allow a short SQLite commit to finish without tying up the host behind a long transaction.
_FOREGROUND_DB_TIMEOUT = 0.1
ConversationStatus = Literal["queued", "running", "done", "failed", "timeout"]
_INITIALIZED_DBS: dict[Path, tuple[int, int, int]] = {}
# An in-place overwrite can preserve both file identity and creation time on Windows.
_INITIALIZED_DB_CONTENTS: dict[Path, tuple[int, int]] = {}


class StoreBusyError(RuntimeError):
    """A foreground request could not take a required lock promptly."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class AcceptanceResult(BaseModel):
    cmd: str | list[str]
    exit_code: int
    tail: str


_DISPATCH_FIELDS = {
    "snapshot", "snapshot_sha", "snapshot_overlay_hash", "snapshot_skipped_paths",
    "changed_paths", "pending_ignored_paths", "warnings", "acceptance",
    "extra_read_dirs", "diff_status", "design_doc",
}


class ConversationRecord(BaseModel):
    conv_id: str
    harness: Harness
    peer: Peer | None = None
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
    turn_count: int = 1
    status: ConversationStatus = "done"
    cleaned: bool = False
    pid: int | None = None
    run_id: str | None = None
    original_prompt: str | None = Field(default=None, exclude=True, repr=False)
    retry_of: str | None = None
    allow_unsandboxed_write: bool = Field(default=False, exclude=True)
    snapshot: Literal["head", "working"] | None = None
    design_doc: str | None = None
    snapshot_sha: str | None = None
    snapshot_overlay_hash: str | None = None
    snapshot_skipped_paths: list[str] = Field(default_factory=list)
    # Read compatibility only; new dispatches never select a write protocol.
    write_mode: str = Field(default="direct", exclude=True, repr=False)
    extra_read_dirs: list[str] = Field(default_factory=list)
    changed_paths: list[str] = Field(default_factory=list)
    pending_ignored_paths: list[str] = Field(default_factory=list, repr=False)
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
    created_at: str
    updated_at: str

    @computed_field
    @property
    def resumable(self) -> bool:
        return bool(
            self.remote_session_id and self.write_mode != "blocks" and not self.cleaned and self.error_code != "cancelled"
            and self.status not in IN_PROGRESS and Path(self.cwd).is_dir()
        )


def reject_legacy_blocks(conv: ConversationRecord) -> None:
    if conv.write_mode == "blocks":
        raise ValueError(
            'write_mode="blocks" has been removed. This legacy conversation cannot be continued or retried. '
            "Submit a new dispatch after explicitly reviewing direct-write permissions."
        )


class TrioStore:
    """SQLite persistence under <repo>/.trio/state.db."""

    def __init__(self, repo_root: Path, *, read_only: bool = False, nonblocking: bool = False, resolved: bool = False):
        self.repo_root = repo_root if resolved else canonical_repo(repo_root)
        self.nonblocking = nonblocking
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
        self._worktree_locked: ContextVar[bool] = ContextVar("worktree_locked", default=False)

    @contextmanager
    def worktree_lock(self):
        """Serialize Git preparation and delivery without holding a SQLite write lock.

        When both locks are needed, always take this lock before write_transaction.
        Nested calls on the same store reuse the current lock.
        """
        if self._worktree_locked.get():
            yield
            return
        if self._transaction.get() is not None:
            raise RuntimeError("Acquire worktree_lock before write_transaction.")
        self._ensure_initialized()
        with (self.trio_dir / "worktree.lock").open("a+b") as lock:
            if os.name == "nt":
                import msvcrt

                if lock.seek(0, os.SEEK_END) == 0:
                    lock.write(b"\0")
                    lock.flush()
                while True:
                    lock.seek(0)
                    try:
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as exc:
                        if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                            raise
                        if self.nonblocking:
                            raise StoreBusyError("Another Trio operation is using the worktree.") from exc
                        time.sleep(0.05)
            else:
                import fcntl

                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | (fcntl.LOCK_NB if self.nonblocking else 0))
                except OSError as exc:
                    if self.nonblocking and exc.errno in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
                        raise StoreBusyError("Another Trio operation is using the worktree.") from exc
                    raise
            token = self._worktree_locked.set(True)
            try:
                yield
            finally:
                self._worktree_locked.reset(token)
                if os.name == "nt":
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            raise RuntimeError("Cannot modify the state through a read-only store.")
        self.trio_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=_FOREGROUND_DB_TIMEOUT if self.nonblocking else 30.0)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _connection(self, uri: str | None = None):
        """Include statement and commit failures when reporting a busy database."""
        try:
            conn = self._connect() if uri is None else sqlite3.connect(
                uri, uri=True, timeout=_FOREGROUND_DB_TIMEOUT if self.nonblocking else 5.0,
            )
            with closing(conn), conn:
                yield conn
        except sqlite3.OperationalError as exc:
            if self.nonblocking and (getattr(exc, "sqlite_errorcode", 0) & 0xff) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise StoreBusyError("Another Trio operation is using the state database.") from exc
            raise

    @contextmanager
    def write_transaction(self, *, exclusive: bool = False):
        """Exclude new runs while modifying artifacts referenced by the store."""
        if self._transaction.get() is not None:
            yield
            return
        self._ensure_initialized()
        with self._connection() as conn:
            conn.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN IMMEDIATE")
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
        with self._connection() as conn:
            yield conn

    @contextmanager
    def _read_connection(self):
        if (transaction := self._transaction.get()) is not None:
            yield transaction
            return
        if not self.read_only:
            self._ensure_initialized()
            with self._connection() as conn:
                yield conn
            return

        if not self.db_path.is_file():
            yield None
            return

        uri = self.db_path.as_uri() + "?mode=ro"
        try:
            with self._connection(uri) as conn:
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
            with self._connection(uri + "&immutable=1") as conn:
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
        if self._cached_workspace():
            self._initialized = True
            return
        self.trio_dir.mkdir(parents=True, exist_ok=True)
        try:
            with (self.trio_dir / ".gitignore").open("xb") as ignore_file:
                ignore_file.write(b"*\n")
        except FileExistsError:
            pass
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        self.scratch_ctx_dir.mkdir(parents=True, exist_ok=True)
        with self._connection() as conn:
            # A new process or a changed database needs a schema read, not a write
            # transaction, when another process has already initialized the store.
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversations)")}
            required = (set(ConversationRecord.model_fields) - _DISPATCH_FIELDS - {"write_mode", "accept_cmd", "peer"}) | {"dispatch_details"}
            if required <= columns and conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete":
                self._remember_initialized()
                return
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
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversations)")}
            for name, kind in (
                ("role", "TEXT"),
                ("effort", "TEXT"), ("model", "TEXT"), ("timeout_sec", "INTEGER"), ("base_sha", "TEXT"),
                ("run_id", "TEXT"), ("verdict", "TEXT"),
                ("original_prompt", "TEXT"), ("retry_of", "TEXT"),
                ("cleaned", "INTEGER NOT NULL DEFAULT 0"),
                ("allow_unsandboxed_write", "INTEGER NOT NULL DEFAULT 0"),
                ("dispatch_details", "TEXT"),
                ("error_code", "TEXT"), ("applied_at", "TEXT"), ("applied_patch_hash", "TEXT"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE conversations ADD COLUMN {name} {kind}")

        self._remember_initialized()

    def _remember_initialized(self) -> None:
        stat = self.db_path.stat()
        _INITIALIZED_DBS[self.db_path] = (stat.st_dev, stat.st_ino, stat.st_ctime_ns)
        _INITIALIZED_DB_CONTENTS[self.db_path] = (stat.st_mtime_ns, stat.st_size)
        self._initialized = True

    def _cached_workspace(self) -> bool:
        try:
            stat = self.db_path.stat()
        except FileNotFoundError:
            return False
        return (
            (stat.st_dev, stat.st_ino, stat.st_ctime_ns) == _INITIALIZED_DBS.get(self.db_path)
            and (stat.st_mtime_ns, stat.st_size) == _INITIALIZED_DB_CONTENTS.get(self.db_path)
            and (self.trio_dir / ".gitignore").is_file()
            and all(path.is_dir() for path in (self.logs_dir, self.worktrees_dir, self.scratch_ctx_dir))
        )

    def _ensure_initialized(self) -> None:
        if not self._initialized:
            if self._cached_workspace():
                self._initialized = True
                return
            self.init_workspace()

    def save_conversation(self, conv: ConversationRecord, *, start_reply: bool = False) -> None:
        details = {}
        if conv.mode == "dispatch" or conv.write_mode == "blocks":
            details = conv.model_dump(include=_DISPATCH_FIELDS)
            details["accept_cmd"] = conv.accept_cmd
            if conv.write_mode == "blocks":
                details["write_mode"] = "blocks"
        elif conv.warnings:
            details["warnings"] = conv.warnings
        if conv.peer:
            details["peer"] = conv.peer
        with self._write_connection() as conn:
            result = conn.execute(
                """
                INSERT INTO conversations (
                    conv_id, harness, role, mode, remote_session_id, cwd,
                    worktree_path, branch_name, effort, model, timeout_sec, base_sha,
                    turn_count,
                    status, pid, run_id, last_summary, last_response, diff_stat,
                    diff_excerpt, error, verdict, created_at, updated_at,
                    original_prompt, retry_of, cleaned, allow_unsandboxed_write, dispatch_details, error_code,
                    applied_at, applied_patch_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    updated_at=excluded.updated_at,
                    original_prompt=excluded.original_prompt,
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
                    conv.created_at,
                    conv.updated_at,
                    conv.original_prompt,
                    conv.retry_of,
                    conv.cleaned,
                    conv.allow_unsandboxed_write,
                    json.dumps(details) if details else None,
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
        # Older databases may carry retired columns or JSON fields. Pydantic ignores
        # those extras; retain only the old write mode to prevent unsafe session replay.
        legacy = json.loads(row.get("data") or "{}")
        details = json.loads(row.get("dispatch_details") or "{}")
        data = legacy | row | details
        # Retired role labels in old metadata do not identify a task route.
        data["role"] = row.get("role") if row.get("role") in ROLE_MODES else None
        data["peer"] = details.get("peer")
        if any(source.get("write_mode") == "blocks" for source in (legacy, row, details)):
            data["write_mode"] = "blocks"
        data["status"] = status
        data["cleaned"] = bool(row.get("cleaned")) or row["status"] == "cleaned"
        return ConversationRecord.model_validate(data)

    def get_conversation(self, conv_id: str) -> ConversationRecord:
        with self._read_connection() as conn:
            row = conn.execute("SELECT * FROM conversations WHERE conv_id = ?", (conv_id,)).fetchone() if conn else None
        if not row:
            raise KeyError(f"Unknown conversation ID: {conv_id}")
        return self._row_to_record(row)

    def get_response(self, conv_id: str) -> ConversationRecord:
        """Read the reply and worker state without loading prompts or diffs, even on older schemas."""
        fields = (
            "conv_id", "harness", "mode", "cwd", "status", "pid", "run_id", "last_response",
            "verdict", "error_code", "error", "created_at", "updated_at", "dispatch_details",
        )
        with self._read_connection() as conn:
            if conn is not None:
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversations)")}
                selection = ", ".join(field for field in fields if field in columns)
                row = conn.execute(f"SELECT {selection} FROM conversations WHERE conv_id = ?", (conv_id,)).fetchone()
                if row:
                    return self._row_to_record(row)
        raise KeyError(f"Unknown conversation ID: {conv_id}")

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
        with self._connection() as conn:
            conn.execute("VACUUM")

    def set_worker_pid(self, conv_id: str, run_id: str, pid: int) -> None:
        with self._write_connection() as conn:
            conn.execute(
                "UPDATE conversations SET pid = ? WHERE conv_id = ? AND run_id = ? "
                "AND pid IS NULL AND status IN ('queued', 'running')",
                (pid, conv_id, run_id),
            )

    def fail_running_worker(self, conv_id: str, pid: int | None, error: str) -> bool:
        with self._write_connection() as conn:
            result = conn.execute(
                """
                UPDATE conversations SET status = 'failed', error = ?, last_summary = ?, last_response = '', updated_at = ?,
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
