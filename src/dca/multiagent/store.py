"""SQLite persistence for TaskPlan, SubTask, and replayable task events.

This is intentionally separate from ``SessionStore`` (session/turn/approval).
The multi-agent task plan has a different lifecycle and must not couple to
LangGraph checkpoint schema.

All schema SQL is parameterized.  State changes and their event rows are
written in one ``BEGIN IMMEDIATE`` transaction.  No API keys or full model
conversations are stored.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dca.events.redact import redact, redact_text
from dca.multiagent.models import (
    AgentRole,
    SubTask,
    SubTaskResult,
    SubTaskStatus,
    TaskValidationError,
)
from dca.multiagent.state import StatusTransition, TaskStateMachine

SCHEMA_VERSION = 3
_TERMINAL_STATUSES = {
    SubTaskStatus.SUCCEEDED,
    SubTaskStatus.FAILED,
    SubTaskStatus.CANCELLED,
}
_ACTIVE_PLAN_STATUSES = {"pending", "running", "interrupted", "needs_review"}
_STATUS_EVENT_TYPES = {
    SubTaskStatus.PENDING: "task_retry",
    SubTaskStatus.READY: "task_ready",
    SubTaskStatus.RUNNING: "task_started",
    SubTaskStatus.BLOCKED: "task_blocked",
    SubTaskStatus.SUCCEEDED: "task_succeeded",
    SubTaskStatus.FAILED: "task_failed",
    SubTaskStatus.CANCELLED: "task_cancelled",
    SubTaskStatus.INTERRUPTED: "task_interrupted",
    SubTaskStatus.NEEDS_REVIEW: "task_needs_review",
}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _json(value: Any) -> str:
    return json.dumps(redact(value), ensure_ascii=False, sort_keys=True)


class TaskStoreError(Exception):
    pass


@dataclass(frozen=True)
class TaskPlanRecord:
    plan_id: str
    user_request: str
    workspace: str
    created_at: str
    updated_at: str
    status: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "user_request": self.user_request,
            "workspace": self.workspace,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "status": self.status,
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class TaskEventRecord:
    event_id: str
    plan_id: str
    task_id: str
    event_type: str
    old_status: str
    new_status: str
    timestamp: str
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "plan_id": self.plan_id,
            "task_id": self.task_id,
            "event_type": self.event_type,
            "old_status": self.old_status,
            "new_status": self.new_status,
            "timestamp": self.timestamp,
            "payload": self.payload,
        }


@dataclass(frozen=True)
class RecoverySummary:
    plans: tuple[TaskPlanRecord, ...] = ()
    interrupted: tuple[str, ...] = ()
    needs_review: tuple[str, ...] = ()
    blocked: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    workspace_missing: bool = False

    @property
    def empty(self) -> bool:
        return not (self.plans or self.interrupted or self.needs_review or self.errors)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plans": [plan.to_dict() for plan in self.plans],
            "interrupted": list(self.interrupted),
            "needs_review": list(self.needs_review),
            "blocked": list(self.blocked),
            "errors": list(self.errors),
            "workspace_missing": self.workspace_missing,
        }


class TaskStore:
    def __init__(self, workspace_root: str | Path, *, db_path: Path | None = None) -> None:
        self.workspace_root = Path(workspace_root).resolve(strict=True)
        self.db_path = db_path or self.workspace_root / ".dca" / "multiagent.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_lock = threading.Lock()
        try:
            self._initialize()
        except sqlite3.DatabaseError as exc:
            raise TaskStoreError(f"多 Agent 数据库损坏或不可读 {self.db_path}: {exc}") from exc

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path), timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection

    def _initialize(self) -> None:
        with self._init_lock, self._connect() as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise TaskStoreError(
                    f"多 Agent 数据库版本 {version} 高于程序支持的 {SCHEMA_VERSION}"
                )
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS task_plans (
                    plan_id TEXT PRIMARY KEY,
                    user_request TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS sub_tasks (
                    plan_id TEXT NOT NULL REFERENCES task_plans(plan_id) ON DELETE CASCADE,
                    task_id TEXT NOT NULL,
                    parent_task_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    role TEXT NOT NULL,
                    input_context TEXT NOT NULL DEFAULT '',
                    workspace_id TEXT NOT NULL DEFAULT '',
                    timeout_s REAL NOT NULL DEFAULT 120,
                    estimated_budget INTEGER NOT NULL DEFAULT 0,
                    dependencies_json TEXT NOT NULL DEFAULT '[]',
                    read_paths_json TEXT NOT NULL DEFAULT '[]',
                    write_paths_json TEXT NOT NULL DEFAULT '[]',
                    allowed_tools_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    updated_at TEXT NOT NULL,
                    error TEXT NOT NULL DEFAULT '',
                    error_type TEXT NOT NULL DEFAULT '',
                    result_json TEXT NOT NULL DEFAULT 'null',
                    actual_usage_json TEXT NOT NULL DEFAULT '{}',
                    verification_evidence_json TEXT NOT NULL DEFAULT '[]',
                    PRIMARY KEY (plan_id, task_id)
                );

                CREATE TABLE IF NOT EXISTS task_events (
                    event_id TEXT PRIMARY KEY,
                    plan_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    old_status TEXT NOT NULL DEFAULT '',
                    new_status TEXT NOT NULL DEFAULT '',
                    timestamp TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE INDEX IF NOT EXISTS idx_task_events_plan
                    ON task_events(plan_id, timestamp);
                CREATE INDEX IF NOT EXISTS idx_task_events_task
                    ON task_events(task_id, timestamp);
                CREATE INDEX IF NOT EXISTS idx_tasks_plan_status
                    ON sub_tasks(plan_id, status);

                CREATE TABLE IF NOT EXISTS task_worktrees (
                    worktree_id TEXT PRIMARY KEY,
                    plan_id TEXT NOT NULL,
                    task_id TEXT NOT NULL UNIQUE,
                    agent_id TEXT NOT NULL,
                    workspace_path TEXT NOT NULL,
                    branch_name TEXT NOT NULL,
                    base_commit TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_error TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_task_worktrees_plan
                    ON task_worktrees(plan_id, status);
                """
            )
            if version < SCHEMA_VERSION:
                self._migrate(connection, version)
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.commit()

    @staticmethod
    def _migrate(connection: sqlite3.Connection, version: int) -> None:
        """Add Phase-A columns to a v1 task database without dropping data."""
        if version < 2:
            existing = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(sub_tasks)").fetchall()
            }
            columns = {
                "input_context": "TEXT NOT NULL DEFAULT ''",
                "workspace_id": "TEXT NOT NULL DEFAULT ''",
                "timeout_s": "REAL NOT NULL DEFAULT 120",
                "estimated_budget": "INTEGER NOT NULL DEFAULT 0",
            }
            for name, definition in columns.items():
                if name not in existing:
                    connection.execute(f"ALTER TABLE sub_tasks ADD COLUMN {name} {definition}")
        if version < 3:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS task_worktrees (
                   worktree_id TEXT PRIMARY KEY,
                   plan_id TEXT NOT NULL,
                   task_id TEXT NOT NULL UNIQUE,
                   agent_id TEXT NOT NULL,
                   workspace_path TEXT NOT NULL,
                   branch_name TEXT NOT NULL,
                   base_commit TEXT NOT NULL,
                   status TEXT NOT NULL,
                   created_at TEXT NOT NULL,
                   updated_at TEXT NOT NULL,
                   last_error TEXT NOT NULL DEFAULT ''
                )"""
            )
            connection.execute(
                """CREATE INDEX IF NOT EXISTS idx_task_worktrees_plan
                   ON task_worktrees(plan_id, status)"""
            )

    # ------------------------------------------------------------------ plans
    def create_plan(
        self,
        user_request: str,
        workspace: str | Path,
        *,
        plan_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        status: str = "pending",
    ) -> TaskPlanRecord:
        if not user_request.strip():
            raise TaskStoreError("user_request 不能为空")
        now = _now()
        record = TaskPlanRecord(
            plan_id=plan_id or f"plan-{uuid.uuid4().hex[:16]}",
            user_request=redact_text(user_request),
            workspace=str(Path(workspace).resolve()),
            created_at=now,
            updated_at=now,
            status=status,
            metadata=dict(metadata or {}),
        )
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """INSERT INTO task_plans
                       (plan_id, user_request, workspace, created_at, updated_at,
                        status, metadata_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        record.plan_id,
                        record.user_request,
                        record.workspace,
                        record.created_at,
                        record.updated_at,
                        record.status,
                        _json(record.metadata),
                    ),
                )
                connection.commit()
        except sqlite3.IntegrityError as exc:
            raise TaskStoreError(f"TaskPlan 已存在: {record.plan_id}") from exc
        except sqlite3.DatabaseError as exc:
            raise TaskStoreError(f"创建 TaskPlan 失败: {exc}") from exc
        return record

    def get_plan(self, plan_id: str) -> TaskPlanRecord:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM task_plans WHERE plan_id = ?", (plan_id,)
            ).fetchone()
        if row is None:
            raise TaskStoreError(f"TaskPlan 不存在: {plan_id}")
        return _plan_from_row(row)

    def list_plans(self, *, limit: int = 50) -> list[TaskPlanRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM task_plans ORDER BY updated_at DESC, created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_plan_from_row(row) for row in rows]

    def update_plan_status(self, plan_id: str, status: str) -> TaskPlanRecord:
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE task_plans SET status = ?, updated_at = ? WHERE plan_id = ?",
                (status, now, plan_id),
            )
            if cursor.rowcount == 0:
                connection.rollback()
                raise TaskStoreError(f"TaskPlan 不存在: {plan_id}")
            connection.commit()
        return self.get_plan(plan_id)

    # --------------------------------------------------------------- worktrees
    def save_worktree(self, profile: Any) -> None:
        now = _now()
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """INSERT INTO task_worktrees
                       (worktree_id, plan_id, task_id, agent_id, workspace_path,
                        branch_name, base_commit, status, created_at, updated_at,
                        last_error)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(task_id) DO UPDATE SET
                         agent_id=excluded.agent_id,
                         workspace_path=excluded.workspace_path,
                         branch_name=excluded.branch_name,
                         base_commit=excluded.base_commit,
                         status=excluded.status,
                         updated_at=excluded.updated_at,
                         last_error=excluded.last_error""",
                    (
                        profile.worktree_id,
                        profile.plan_id,
                        profile.task_id,
                        profile.agent_id,
                        profile.workspace_path,
                        profile.branch_name,
                        profile.base_commit,
                        profile.status.value,
                        profile.created_at or now,
                        profile.updated_at or now,
                        profile.last_error,
                    ),
                )
                connection.commit()
        except sqlite3.DatabaseError as exc:
            raise TaskStoreError(f"保存 Worktree 失败: {exc}") from exc

    def get_worktree(self, task_id: str) -> Any:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM task_worktrees WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None:
            return None
        return _worktree_from_row(row)

    def list_worktrees(self, *, plan_id: str | None = None) -> list[Any]:
        if plan_id:
            query = "SELECT * FROM task_worktrees WHERE plan_id = ? ORDER BY updated_at DESC"
            args: tuple[Any, ...] = (plan_id,)
        else:
            query = "SELECT * FROM task_worktrees ORDER BY updated_at DESC"
            args = ()
        with self._connect() as connection:
            rows = connection.execute(query, args).fetchall()
        return [_worktree_from_row(row) for row in rows]

    def update_worktree_status(
        self,
        task_id: str,
        status: Any,
        *,
        last_error: str = "",
    ) -> Any:
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """UPDATE task_worktrees SET status=?, updated_at=?, last_error=?
                   WHERE task_id=?""",
                (
                    getattr(status, "value", str(status)),
                    now,
                    redact_text(last_error),
                    task_id,
                ),
            )
            if cursor.rowcount == 0:
                connection.rollback()
                raise TaskStoreError(f"Worktree 不存在: {task_id}")
            connection.commit()
        profile = self.get_worktree(task_id)
        if profile is None:
            raise TaskStoreError(f"Worktree 不存在: {task_id}")
        return profile

    # ------------------------------------------------------------------ tasks
    def save_task(self, task: SubTask, *, plan_id: str | None = None) -> None:
        pid = plan_id or task.plan_id
        if not pid:
            raise TaskStoreError("save_task 需要 plan_id")
        now = _now()
        created = task.created_at or now
        updated = task.updated_at or now
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                existed = self._task_exists(connection, pid, task.task_id)
                connection.execute(
                    """INSERT INTO sub_tasks
                       (plan_id, task_id, parent_task_id, title, objective, task_type,
                        role, input_context, workspace_id, timeout_s, estimated_budget,
                        dependencies_json, read_paths_json, write_paths_json,
                        allowed_tools_json, status, attempt_count, created_at, started_at,
                        finished_at, updated_at, error, error_type, result_json,
                        actual_usage_json, verification_evidence_json)
                       VALUES (
                         ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                         ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                       )
                       ON CONFLICT(plan_id, task_id) DO UPDATE SET
                         parent_task_id=excluded.parent_task_id,
                         title=excluded.title,
                         objective=excluded.objective,
                         task_type=excluded.task_type,
                         role=excluded.role,
                         input_context=excluded.input_context,
                         workspace_id=excluded.workspace_id,
                         timeout_s=excluded.timeout_s,
                         estimated_budget=excluded.estimated_budget,
                         dependencies_json=excluded.dependencies_json,
                         read_paths_json=excluded.read_paths_json,
                         write_paths_json=excluded.write_paths_json,
                         allowed_tools_json=excluded.allowed_tools_json,
                         attempt_count=excluded.attempt_count,
                         started_at=excluded.started_at,
                         finished_at=excluded.finished_at,
                         updated_at=excluded.updated_at,
                         error=excluded.error,
                         error_type=excluded.error_type,
                         result_json=excluded.result_json,
                         actual_usage_json=excluded.actual_usage_json,
                         verification_evidence_json=excluded.verification_evidence_json""",
                    (
                        pid,
                        task.task_id,
                        task.parent_task_id,
                        redact_text(task.title),
                        redact_text(task.objective),
                        task.task_type,
                        task.assigned_agent.value,
                        redact_text(task.input_context),
                        task.workspace_id,
                        task.timeout_s,
                        task.estimated_budget,
                        _json(list(task.dependencies)),
                        _json(list(task.read_paths)),
                        _json(list(task.write_paths)),
                        _json(sorted(task.allowed_tools)),
                        task.status.value,
                        task.attempt_count,
                        created,
                        task.started_at or None,
                        task.finished_at or None,
                        updated,
                        redact_text(task.error),
                        task.error_type,
                        _json(task.result.to_dict() if task.result else None),
                        _json(task.actual_usage),
                        _json(list(task.verification_evidence)),
                    ),
                )
                if not existed:
                    self._append_event(
                        connection,
                        plan_id=pid,
                        task_id=task.task_id,
                        event_type="task.created",
                        old_status="",
                        new_status=task.status.value,
                        payload={"title": task.title, "role": task.assigned_agent.value},
                    )
                connection.commit()
        except sqlite3.DatabaseError as exc:
            raise TaskStoreError(f"保存子任务失败: {exc}") from exc

    def save_tasks(self, tasks: Iterable[SubTask], *, plan_id: str | None = None) -> None:
        for task in tasks:
            self.save_task(task, plan_id=plan_id)

    def get_task(self, plan_id: str, task_id: str) -> SubTask:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM sub_tasks WHERE plan_id = ? AND task_id = ?",
                (plan_id, task_id),
            ).fetchone()
        if row is None:
            raise TaskStoreError(f"SubTask 不存在: {plan_id}/{task_id}")
        return _task_from_row(row)

    def list_tasks(self, plan_id: str) -> list[SubTask]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM sub_tasks WHERE plan_id = ? ORDER BY created_at, task_id",
                (plan_id,),
            ).fetchall()
        return [_task_from_row(row) for row in rows]

    def update_task_status(
        self,
        plan_id: str,
        task_id: str,
        new_status: SubTaskStatus,
        *,
        reason: str = "",
        safe_recovery: bool = False,
        retry: bool = False,
        error: str = "",
        error_type: str = "",
        result: SubTaskResult | None = None,
        actual_usage: dict[str, Any] | None = None,
        verification_evidence: Sequence[str] | None = None,
    ) -> StatusTransition:
        """Atomically validate, persist status + event, and return transition."""
        now = _now()
        with self._connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT status FROM sub_tasks WHERE plan_id = ? AND task_id = ?",
                    (plan_id, task_id),
                ).fetchone()
                if row is None:
                    raise TaskStoreError(f"SubTask 不存在: {plan_id}/{task_id}")
                old = SubTaskStatus(str(row["status"]))
                transition = TaskStateMachine.transition(
                    old,
                    new_status,
                    reason=reason,
                    safe_recovery=safe_recovery,
                    retry=retry,
                )
                done = now if new_status in _TERMINAL_STATUSES else None
                started = now if new_status is SubTaskStatus.RUNNING else None
                connection.execute(
                    """UPDATE sub_tasks SET
                         status=?, updated_at=?,
                         started_at=COALESCE(started_at, ?),
                         finished_at=?,
                         error=?, error_type=?,
                         result_json=COALESCE(?, result_json),
                         actual_usage_json=COALESCE(?, actual_usage_json),
                         verification_evidence_json=COALESCE(?, verification_evidence_json)
                       WHERE plan_id=? AND task_id=?""",
                    (
                        new_status.value,
                        now,
                        started,
                        done,
                        redact_text(error),
                        error_type,
                        _json(result.to_dict()) if result is not None else None,
                        _json(actual_usage) if actual_usage is not None else None,
                        _json(list(verification_evidence))
                        if verification_evidence is not None
                        else None,
                        plan_id,
                        task_id,
                    ),
                )
                self._append_event(
                    connection,
                    plan_id=plan_id,
                    task_id=task_id,
                    event_type=_STATUS_EVENT_TYPES.get(new_status, new_status.value),
                    old_status=old.value,
                    new_status=new_status.value,
                    payload={
                        "reason": reason,
                        "safe_recovery": safe_recovery,
                        "retry": retry,
                        "error": error,
                        "error_type": error_type,
                    },
                )
                connection.commit()
                return transition
            except BaseException:
                connection.rollback()
                raise

    # ----------------------------------------------------------------- events
    def append_event(
        self,
        *,
        plan_id: str,
        task_id: str,
        event_type: str,
        old_status: str = "",
        new_status: str = "",
        payload: dict[str, Any] | None = None,
    ) -> TaskEventRecord:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            record = self._append_event(
                connection,
                plan_id=plan_id,
                task_id=task_id,
                event_type=event_type,
                old_status=old_status,
                new_status=new_status,
                payload=payload or {},
            )
            connection.commit()
            return record

    def list_events(
        self,
        *,
        plan_id: str | None = None,
        task_id: str | None = None,
        limit: int = 500,
    ) -> list[TaskEventRecord]:
        clauses: list[str] = []
        args: list[Any] = []
        if plan_id:
            clauses.append("plan_id = ?")
            args.append(plan_id)
        if task_id:
            clauses.append("task_id = ?")
            args.append(task_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        args.append(limit)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM task_events{where} ORDER BY timestamp, rowid LIMIT ?",
                args,
            ).fetchall()
        return [_event_from_row(row) for row in rows]

    # ---------------------------------------------------------------- recovery
    def recover_incomplete_tasks(self) -> RecoverySummary:
        """Apply conservative recovery rules; never re-execute writes."""
        plans: list[TaskPlanRecord] = []
        interrupted: list[str] = []
        needs_review: list[str] = []
        blocked: list[str] = []
        errors: list[str] = []
        for plan in self.list_plans(limit=100):
            if plan.status not in _ACTIVE_PLAN_STATUSES:
                continue
            plans.append(plan)
            if not Path(plan.workspace).is_dir():
                errors.append(f"{plan.plan_id}: 工作区不可访问: {plan.workspace}")
                continue
            plan_needs_review = False
            plan_interrupted = False
            for task in self.list_tasks(plan.plan_id):
                if task.status is SubTaskStatus.RUNNING:
                    if task.write_paths:
                        try:
                            self.update_task_status(
                                plan.plan_id,
                                task.task_id,
                                SubTaskStatus.NEEDS_REVIEW,
                                reason="running write task recovered after restart",
                            )
                            needs_review.append(f"{plan.plan_id}/{task.task_id}")
                            plan_needs_review = True
                        except (TaskStoreError, TaskValidationError) as exc:
                            errors.append(f"{plan.plan_id}/{task.task_id}: {exc}")
                    else:
                        try:
                            self.update_task_status(
                                plan.plan_id,
                                task.task_id,
                                SubTaskStatus.INTERRUPTED,
                                reason="running read-only task recovered after restart",
                            )
                            interrupted.append(f"{plan.plan_id}/{task.task_id}")
                            plan_interrupted = True
                        except (TaskStoreError, TaskValidationError) as exc:
                            errors.append(f"{plan.plan_id}/{task.task_id}: {exc}")
                elif task.status is SubTaskStatus.BLOCKED:
                    blocked.append(f"{plan.plan_id}/{task.task_id}")
            if plan_needs_review:
                self.update_plan_status(plan.plan_id, "needs_review")
            elif plan_interrupted:
                self.update_plan_status(plan.plan_id, "interrupted")
        return RecoverySummary(
            plans=tuple(plans),
            interrupted=tuple(interrupted),
            needs_review=tuple(needs_review),
            blocked=tuple(blocked),
            errors=tuple(errors),
            workspace_missing=any("工作区不可访问" in error for error in errors),
        )

    # ----------------------------------------------------------------- helpers
    @staticmethod
    def _task_exists(connection: sqlite3.Connection, plan_id: str, task_id: str) -> bool:
        row = connection.execute(
            "SELECT 1 FROM sub_tasks WHERE plan_id = ? AND task_id = ?",
            (plan_id, task_id),
        ).fetchone()
        return row is not None

    @staticmethod
    def _append_event(
        connection: sqlite3.Connection,
        *,
        plan_id: str,
        task_id: str,
        event_type: str,
        old_status: str,
        new_status: str,
        payload: dict[str, Any],
    ) -> TaskEventRecord:
        record = TaskEventRecord(
            event_id=f"te-{uuid.uuid4().hex}",
            plan_id=plan_id,
            task_id=task_id,
            event_type=event_type,
            old_status=old_status,
            new_status=new_status,
            timestamp=_now(),
            payload=redact(payload),
        )
        connection.execute(
            """INSERT INTO task_events
               (event_id, plan_id, task_id, event_type, old_status, new_status,
                timestamp, payload_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                record.event_id,
                record.plan_id,
                record.task_id,
                record.event_type,
                record.old_status,
                record.new_status,
                record.timestamp,
                _json(record.payload),
            ),
        )
        return record


def _plan_from_row(row: sqlite3.Row) -> TaskPlanRecord:
    return TaskPlanRecord(
        plan_id=str(row["plan_id"]),
        user_request=str(row["user_request"]),
        workspace=str(row["workspace"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        status=str(row["status"]),
        metadata=json.loads(row["metadata_json"] or "{}"),
    )


def _task_from_row(row: sqlite3.Row) -> SubTask:
    result_raw = json.loads(row["result_json"] or "null")
    result = None
    if isinstance(result_raw, dict):
        result = SubTaskResult(
            task_id=str(result_raw.get("task_id", row["task_id"])),
            status=SubTaskStatus(str(result_raw.get("status", "failed"))),
            summary=str(result_raw.get("summary", "")),
            files_changed=tuple(str(x) for x in result_raw.get("files_changed", [])),
            evidence=tuple(str(x) for x in result_raw.get("evidence", [])),
            tests_run=tuple(str(x) for x in result_raw.get("tests_run", [])),
            tests_passed=int(result_raw.get("tests_passed", 0)),
            tests_failed=int(result_raw.get("tests_failed", 0)),
            unresolved_issues=tuple(str(x) for x in result_raw.get("unresolved_issues", [])),
            actual_usage=dict(result_raw.get("actual_usage", {})),
            elapsed_s=float(result_raw.get("elapsed_s", 0)),
            retryable=bool(result_raw.get("retryable", False)),
            error_type=str(result_raw.get("error_type", "")),
            error=str(result_raw.get("error", "")),
        )
    return SubTask(
        task_id=str(row["task_id"]),
        plan_id=str(row["plan_id"]),
        parent_task_id=str(row["parent_task_id"]),
        title=str(row["title"]),
        objective=str(row["objective"]),
        task_type=str(row["task_type"]),
        assigned_agent=AgentRole(str(row["role"])),
        input_context=str(row["input_context"] or ""),
        workspace_id=str(row["workspace_id"] or ""),
        timeout_s=float(row["timeout_s"]),
        estimated_budget=int(row["estimated_budget"]),
        dependencies=tuple(json.loads(row["dependencies_json"] or "[]")),
        read_paths=tuple(json.loads(row["read_paths_json"] or "[]")),
        write_paths=tuple(json.loads(row["write_paths_json"] or "[]")),
        allowed_tools=frozenset(json.loads(row["allowed_tools_json"] or "[]")),
        status=SubTaskStatus(str(row["status"])),
        attempt_count=int(row["attempt_count"]),
        created_at=str(row["created_at"]),
        started_at=str(row["started_at"] or ""),
        finished_at=str(row["finished_at"] or ""),
        updated_at=str(row["updated_at"]),
        error=str(row["error"]),
        error_type=str(row["error_type"]),
        result=result,
        actual_usage=json.loads(row["actual_usage_json"] or "{}"),
        verification_evidence=tuple(json.loads(row["verification_evidence_json"] or "[]")),
    )


def _event_from_row(row: sqlite3.Row) -> TaskEventRecord:
    return TaskEventRecord(
        event_id=str(row["event_id"]),
        plan_id=str(row["plan_id"]),
        task_id=str(row["task_id"]),
        event_type=str(row["event_type"]),
        old_status=str(row["old_status"]),
        new_status=str(row["new_status"]),
        timestamp=str(row["timestamp"]),
        payload=json.loads(row["payload_json"] or "{}"),
    )


def _worktree_from_row(row: sqlite3.Row) -> Any:
    from dca.multiagent.worktree import WorktreeProfile, WorktreeStatus

    return WorktreeProfile(
        worktree_id=str(row["worktree_id"]),
        plan_id=str(row["plan_id"]),
        task_id=str(row["task_id"]),
        agent_id=str(row["agent_id"]),
        workspace_path=str(row["workspace_path"]),
        branch_name=str(row["branch_name"]),
        base_commit=str(row["base_commit"]),
        status=WorktreeStatus(str(row["status"])),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        last_error=str(row["last_error"]),
    )


__all__ = [
    "RecoverySummary",
    "TaskEventRecord",
    "TaskPlanRecord",
    "TaskStore",
    "TaskStoreError",
]
