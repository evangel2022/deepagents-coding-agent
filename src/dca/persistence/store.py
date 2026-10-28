"""SQLite lifecycle store.

The store keeps application-level session/turn/approval records.  It is not a
LangGraph checkpoint and never pretends to be one: checkpoints live in a
separate SQLite file managed by ``langgraph-checkpoint-sqlite``.

All writes use short ``BEGIN IMMEDIATE`` transactions and WAL mode.  Unique
request IDs make duplicate submissions idempotent; recovery leases prevent two
processes from resuming the same turn concurrently.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dca.errors import (
    PersistenceError,
    RecoveryConflict,
    SessionNotFound,
    TurnNotFound,
)
from dca.events.redact import redact
from dca.events.types import utc_now_iso
from dca.persistence.models import (
    ApprovalRecord,
    ApprovalStatus,
    SessionRecord,
    SessionStatus,
    TurnRecord,
    TurnStatus,
    validate_transition,
)

SCHEMA_VERSION = 1


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


class SessionStore:
    def __init__(self, workspace_root: str | Path, *, db_path: Path | None = None) -> None:
        self.workspace_root = Path(workspace_root).resolve(strict=True)
        self.db_path = db_path or self.workspace_root / ".dca" / "state.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        try:
            self._initialize()
        except sqlite3.DatabaseError as exc:
            raise PersistenceError(
                f"无法打开生命周期数据库 {self.db_path}: {exc}",
                error_type="persistence_corrupt",
            ) from exc

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path), timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._lock, self._connect() as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise PersistenceError(
                    f"生命周期数据库版本 {version} 高于程序支持的 {SCHEMA_VERSION}",
                    error_type="persistence_incompatible",
                )
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    workspace_root TEXT NOT NULL,
                    real_workspace_root TEXT NOT NULL,
                    security_level TEXT NOT NULL,
                    model_label TEXT NOT NULL,
                    policy_sha256 TEXT NOT NULL,
                    config_json TEXT NOT NULL,
                    request_id TEXT UNIQUE,
                    status TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS turns (
                    turn_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                    ordinal INTEGER NOT NULL,
                    request_id TEXT NOT NULL,
                    task TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    error_type TEXT,
                    error_message TEXT,
                    error_detail_json TEXT NOT NULL DEFAULT '{}',
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    cancel_reason TEXT,
                    cancel_requested_at TEXT,
                    checkpoint_thread_id TEXT,
                    checkpoint_id TEXT,
                    checkpoint_ns TEXT,
                    checkpoint_path TEXT,
                    checkpoint_version_json TEXT NOT NULL DEFAULT '{}',
                    resume_count INTEGER NOT NULL DEFAULT 0,
                    runner_pid INTEGER,
                    UNIQUE(session_id, request_id),
                    UNIQUE(session_id, ordinal)
                );

                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL REFERENCES turns(turn_id) ON DELETE CASCADE,
                    tool_call_id TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    args_hash TEXT NOT NULL,
                    args_summary_json TEXT NOT NULL,
                    risk TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT,
                    resolved_at TEXT,
                    source TEXT,
                    reason TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_approvals_turn
                    ON approvals(turn_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_turns_session
                    ON turns(session_id, ordinal);

                CREATE TABLE IF NOT EXISTS turn_locks (
                    turn_id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                """
            )
            if version < SCHEMA_VERSION:
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.commit()

    # ----------------------------------------------------------------- sessions
    def create_session(
        self,
        *,
        workspace_root: Path,
        real_workspace_root: Path,
        security_level: str,
        model_label: str,
        policy_sha256: str,
        config_snapshot: dict[str, Any],
        request_id: str | None = None,
    ) -> SessionRecord:
        request_id = request_id or new_id("req")
        existing = self.find_session_by_request(request_id)
        if existing is not None:
            return existing
        now = utc_now_iso()
        session_id = new_id("s")
        config_json = json.dumps(redact(config_snapshot), ensure_ascii=False, sort_keys=True)
        try:
            with self._write() as connection:
                connection.execute(
                    """
                    INSERT INTO sessions (
                        session_id, created_at, updated_at, workspace_root,
                        real_workspace_root, security_level, model_label,
                        policy_sha256, config_json, request_id, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        now,
                        now,
                        str(workspace_root),
                        str(real_workspace_root),
                        security_level,
                        model_label,
                        policy_sha256,
                        config_json,
                        request_id,
                        SessionStatus.ACTIVE.value,
                    ),
                )
        except sqlite3.IntegrityError:
            existing = self.find_session_by_request(request_id)
            if existing is not None:
                return existing
            raise
        return self.get_session(session_id)

    def find_session_by_request(self, request_id: str) -> SessionRecord | None:
        with self._read() as connection:
            row = connection.execute(
                "SELECT * FROM sessions WHERE request_id = ?", (request_id,)
            ).fetchone()
        return _session_from_row(row) if row else None

    def get_session(self, session_id: str) -> SessionRecord:
        with self._read() as connection:
            row = connection.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        if row is None:
            raise SessionNotFound(
                f"Session 不存在: {session_id}", detail={"session_id": session_id}
            )
        return _session_from_row(row)

    def list_sessions(self, *, limit: int = 50) -> list[SessionRecord]:
        with self._read() as connection:
            rows = connection.execute(
                "SELECT * FROM sessions ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_session_from_row(row) for row in rows]

    def touch_session(self, session_id: str) -> None:
        with self._write() as connection:
            connection.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
                (utc_now_iso(), session_id),
            )

    # -------------------------------------------------------------------- turns
    def create_turn(
        self, session_id: str, *, task: str, request_id: str | None = None
    ) -> TurnRecord:
        self.get_session(session_id)
        request_id = request_id or new_id("req")
        existing = self.find_turn_by_request(session_id, request_id)
        if existing is not None:
            return existing
        now = utc_now_iso()
        turn_id = new_id("t")
        try:
            with self._write() as connection:
                row = connection.execute(
                    "SELECT COALESCE(MAX(ordinal), -1) + 1 FROM turns WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                ordinal = int(row[0])
                connection.execute(
                    """
                    INSERT INTO turns (
                        turn_id, session_id, ordinal, request_id, task, status,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        turn_id,
                        session_id,
                        ordinal,
                        request_id,
                        task,
                        TurnStatus.QUEUED.value,
                        now,
                        now,
                    ),
                )
        except sqlite3.IntegrityError:
            existing = self.find_turn_by_request(session_id, request_id)
            if existing is not None:
                return existing
            raise
        return self.get_turn(turn_id)

    def find_turn_by_request(self, session_id: str, request_id: str) -> TurnRecord | None:
        with self._read() as connection:
            row = connection.execute(
                "SELECT * FROM turns WHERE session_id = ? AND request_id = ?",
                (session_id, request_id),
            ).fetchone()
        return _turn_from_row(row) if row else None

    def get_turn(self, turn_id: str) -> TurnRecord:
        with self._read() as connection:
            row = connection.execute("SELECT * FROM turns WHERE turn_id = ?", (turn_id,)).fetchone()
        if row is None:
            raise TurnNotFound(f"Turn 不存在: {turn_id}", detail={"turn_id": turn_id})
        return _turn_from_row(row)

    def get_session_by_turn(self, turn_id: str) -> SessionRecord:
        with self._read() as connection:
            row = connection.execute(
                """
                SELECT s.* FROM sessions s
                JOIN turns t ON t.session_id = s.session_id
                WHERE t.turn_id = ?
                """,
                (turn_id,),
            ).fetchone()
        if row is None:
            raise TurnNotFound(f"Turn 不存在: {turn_id}", detail={"turn_id": turn_id})
        return _session_from_row(row)

    def list_turns(self, session_id: str) -> list[TurnRecord]:
        with self._read() as connection:
            rows = connection.execute(
                "SELECT * FROM turns WHERE session_id = ? ORDER BY ordinal", (session_id,)
            ).fetchall()
        return [_turn_from_row(row) for row in rows]

    def transition_turn(
        self,
        turn_id: str,
        target: TurnStatus,
        *,
        error_type: str | None = None,
        error_message: str | None = None,
        error_detail: dict[str, Any] | None = None,
    ) -> TurnRecord:
        now = utc_now_iso()
        with self._write() as connection:
            row = connection.execute("SELECT * FROM turns WHERE turn_id = ?", (turn_id,)).fetchone()
            if row is None:
                raise TurnNotFound(f"Turn 不存在: {turn_id}", detail={"turn_id": turn_id})
            current = TurnStatus(row["status"])
            validate_transition(current, target)
            started_at = row["started_at"]
            if target is TurnStatus.RUNNING and started_at is None:
                started_at = now
            finished_at = now if target.terminal else row["finished_at"]
            detail_json = json.dumps(redact(error_detail or {}), ensure_ascii=False, sort_keys=True)
            connection.execute(
                """
                UPDATE turns SET
                    status = ?, updated_at = ?, started_at = ?, finished_at = ?,
                    error_type = ?, error_message = ?, error_detail_json = ?
                WHERE turn_id = ? AND status = ?
                """,
                (
                    target.value,
                    now,
                    started_at,
                    finished_at,
                    error_type,
                    error_message,
                    detail_json,
                    turn_id,
                    current.value,
                ),
            )
            if connection.total_changes == 0:
                raise RecoveryConflict(
                    f"Turn {turn_id} 状态已被并发修改",
                    detail={"expected": current.value, "target": target.value},
                )
        return self.get_turn(turn_id)

    def increment_resume(self, turn_id: str) -> TurnRecord:
        with self._write() as connection:
            connection.execute(
                "UPDATE turns SET resume_count = resume_count + 1, "
                "updated_at = ? WHERE turn_id = ?",
                (utc_now_iso(), turn_id),
            )
        return self.get_turn(turn_id)

    def set_checkpoint(
        self,
        turn_id: str,
        *,
        thread_id: str,
        checkpoint_id: str | None,
        checkpoint_ns: str | None,
        path: Path,
        version: dict[str, Any],
    ) -> TurnRecord:
        with self._write() as connection:
            connection.execute(
                """
                UPDATE turns SET
                    checkpoint_thread_id = ?, checkpoint_id = ?, checkpoint_ns = ?,
                    checkpoint_path = ?, checkpoint_version_json = ?, updated_at = ?
                WHERE turn_id = ?
                """,
                (
                    thread_id,
                    checkpoint_id,
                    checkpoint_ns,
                    str(path),
                    json.dumps(redact(version), ensure_ascii=False, sort_keys=True),
                    utc_now_iso(),
                    turn_id,
                ),
            )
        return self.get_turn(turn_id)

    def set_runner_pid(self, turn_id: str, pid: int | None) -> None:
        with self._write() as connection:
            connection.execute(
                "UPDATE turns SET runner_pid = ?, updated_at = ? WHERE turn_id = ?",
                (pid, utc_now_iso(), turn_id),
            )

    def request_cancel(self, turn_id: str, reason: str) -> TurnRecord:
        now = utc_now_iso()
        with self._write() as connection:
            row = connection.execute("SELECT * FROM turns WHERE turn_id = ?", (turn_id,)).fetchone()
            if row is None:
                raise TurnNotFound(f"Turn 不存在: {turn_id}", detail={"turn_id": turn_id})
            connection.execute(
                """
                UPDATE turns SET cancel_requested = 1, cancel_reason = ?,
                    cancel_requested_at = ?, updated_at = ?
                WHERE turn_id = ?
                """,
                (reason, now, now, turn_id),
            )
        return self.get_turn(turn_id)

    def cancel_reason(self, turn_id: str) -> str | None:
        with self._read() as connection:
            row = connection.execute(
                "SELECT cancel_requested, cancel_reason FROM turns WHERE turn_id = ?",
                (turn_id,),
            ).fetchone()
        if row is None:
            raise TurnNotFound(f"Turn 不存在: {turn_id}", detail={"turn_id": turn_id})
        return row["cancel_reason"] if row["cancel_requested"] else None

    # ---------------------------------------------------------------- approvals
    def record_approval(
        self,
        *,
        approval_id: str,
        session_id: str,
        turn_id: str,
        tool_call_id: str,
        tool: str,
        args_hash: str,
        args_summary: dict[str, Any],
        risk: str,
        expires_at: str | None = None,
    ) -> ApprovalRecord:
        now = utc_now_iso()
        summary = json.dumps(redact(args_summary), ensure_ascii=False, sort_keys=True)
        with self._write() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO approvals (
                    approval_id, session_id, turn_id, tool_call_id, tool,
                    args_hash, args_summary_json, risk, status, created_at,
                    expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval_id,
                    session_id,
                    turn_id,
                    tool_call_id,
                    tool,
                    args_hash,
                    summary,
                    risk,
                    ApprovalStatus.PENDING.value,
                    now,
                    expires_at,
                ),
            )
        return self.get_approval(approval_id)

    def resolve_approval(
        self,
        approval_id: str,
        *,
        status: ApprovalStatus,
        source: str,
        reason: str | None,
    ) -> ApprovalRecord:
        now = utc_now_iso()
        with self._write() as connection:
            row = connection.execute(
                "SELECT status FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                raise PersistenceError(
                    f"审批不存在: {approval_id}", detail={"approval_id": approval_id}
                )
            if row["status"] == ApprovalStatus.PENDING.value:
                connection.execute(
                    """
                    UPDATE approvals SET status = ?, source = ?, reason = ?,
                        resolved_at = ?
                    WHERE approval_id = ? AND status = ?
                    """,
                    (
                        status.value,
                        source,
                        reason,
                        now,
                        approval_id,
                        ApprovalStatus.PENDING.value,
                    ),
                )
        return self.get_approval(approval_id)

    def get_approval(self, approval_id: str) -> ApprovalRecord:
        with self._read() as connection:
            row = connection.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
        if row is None:
            raise PersistenceError(
                f"审批不存在: {approval_id}", detail={"approval_id": approval_id}
            )
        return _approval_from_row(row)

    def list_approvals(self, turn_id: str) -> list[ApprovalRecord]:
        with self._read() as connection:
            rows = connection.execute(
                "SELECT * FROM approvals WHERE turn_id = ? ORDER BY created_at", (turn_id,)
            ).fetchall()
        return [_approval_from_row(row) for row in rows]

    def expire_pending_approvals(self, turn_id: str, reason: str) -> int:
        now = utc_now_iso()
        with self._write() as connection:
            cursor = connection.execute(
                """
                UPDATE approvals SET status = ?, source = 'recovery', reason = ?,
                    resolved_at = ?
                WHERE turn_id = ? AND status = ?
                """,
                (
                    ApprovalStatus.EXPIRED.value,
                    reason,
                    now,
                    turn_id,
                    ApprovalStatus.PENDING.value,
                ),
            )
            return int(cursor.rowcount)

    # ----------------------------------------------------------------- recovery
    def recover_session(
        self, session_id: str, *, reason: str = "process_restart"
    ) -> list[TurnRecord]:
        now = utc_now_iso()
        with self._write() as connection:
            rows = connection.execute(
                "SELECT * FROM turns WHERE session_id = ? AND status IN (?, ?, ?)",
                (
                    session_id,
                    TurnStatus.QUEUED.value,
                    TurnStatus.RUNNING.value,
                    TurnStatus.WAITING_APPROVAL.value,
                ),
            ).fetchall()
            for row in rows:
                connection.execute(
                    """
                    UPDATE turns SET status = ?, error_type = ?, error_message = ?,
                        error_detail_json = ?, updated_at = ?, finished_at = ?
                    WHERE turn_id = ? AND status = ?
                    """,
                    (
                        TurnStatus.INTERRUPTED.value,
                        "process_restart",
                        reason,
                        json.dumps({"reason": reason}),
                        now,
                        now,
                        row["turn_id"],
                        row["status"],
                    ),
                )
                connection.execute(
                    """
                    UPDATE approvals SET status = ?, source = 'recovery', reason = ?,
                        resolved_at = ?
                    WHERE turn_id = ? AND status = ?
                    """,
                    (
                        ApprovalStatus.EXPIRED.value,
                        reason,
                        now,
                        row["turn_id"],
                        ApprovalStatus.PENDING.value,
                    ),
                )
        return [self.get_turn(row["turn_id"]) for row in rows]

    def acquire_turn_lease(self, turn_id: str, *, owner: str, lease_s: int = 60) -> str:
        now = utc_now_iso()
        expires = (
            (datetime.now(UTC) + timedelta(seconds=lease_s))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        with self._write() as connection:
            connection.execute("DELETE FROM turn_locks WHERE expires_at <= ?", (now,))
            row = connection.execute(
                "SELECT owner, expires_at FROM turn_locks WHERE turn_id = ?", (turn_id,)
            ).fetchone()
            if row is not None and row["owner"] != owner:
                raise RecoveryConflict(
                    f"Turn {turn_id} 正在被另一个进程恢复",
                    detail={"turn_id": turn_id, "owner": row["owner"]},
                )
            connection.execute(
                "INSERT INTO turn_locks (turn_id, owner, expires_at) VALUES (?, ?, ?) "
                "ON CONFLICT(turn_id) DO UPDATE SET owner = excluded.owner, "
                "expires_at = excluded.expires_at",
                (turn_id, owner, expires),
            )
        return expires

    def release_turn_lease(self, turn_id: str, *, owner: str) -> None:
        with self._write() as connection:
            connection.execute(
                "DELETE FROM turn_locks WHERE turn_id = ? AND owner = ?", (turn_id, owner)
            )

    def close(self) -> None:
        # Connections are per operation; retained for API symmetry.
        return None


def _session_from_row(row: sqlite3.Row) -> SessionRecord:
    return SessionRecord(
        session_id=row["session_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        workspace_root=row["workspace_root"],
        real_workspace_root=row["real_workspace_root"],
        security_level=row["security_level"],
        model_label=row["model_label"],
        policy_sha256=row["policy_sha256"],
        config_snapshot=json.loads(row["config_json"]),
        request_id=row["request_id"],
        status=SessionStatus(row["status"]),
    )


def _turn_from_row(row: sqlite3.Row) -> TurnRecord:
    return TurnRecord(
        turn_id=row["turn_id"],
        session_id=row["session_id"],
        ordinal=int(row["ordinal"]),
        request_id=row["request_id"],
        task=row["task"],
        status=TurnStatus(row["status"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        error_type=row["error_type"],
        error_message=row["error_message"],
        error_detail=json.loads(row["error_detail_json"] or "{}"),
        cancel_requested=bool(row["cancel_requested"]),
        cancel_reason=row["cancel_reason"],
        cancel_requested_at=row["cancel_requested_at"],
        checkpoint_thread_id=row["checkpoint_thread_id"],
        checkpoint_id=row["checkpoint_id"],
        checkpoint_ns=row["checkpoint_ns"],
        checkpoint_path=row["checkpoint_path"],
        checkpoint_version=json.loads(row["checkpoint_version_json"] or "{}"),
        resume_count=int(row["resume_count"]),
        runner_pid=row["runner_pid"],
    )


def _approval_from_row(row: sqlite3.Row) -> ApprovalRecord:
    return ApprovalRecord(
        approval_id=row["approval_id"],
        session_id=row["session_id"],
        turn_id=row["turn_id"],
        tool_call_id=row["tool_call_id"],
        tool=row["tool"],
        args_hash=row["args_hash"],
        args_summary=json.loads(row["args_summary_json"]),
        risk=row["risk"],
        status=ApprovalStatus(row["status"]),
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        resolved_at=row["resolved_at"],
        source=row["source"],
        reason=row["reason"],
    )
