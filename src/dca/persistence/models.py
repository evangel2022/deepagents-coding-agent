"""Persistent lifecycle records and the strict Turn state machine."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from dca.errors import IllegalTransition


class SessionStatus(StrEnum):
    ACTIVE = "active"
    CLOSED = "closed"


class TurnStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in {
            TurnStatus.COMPLETED,
            TurnStatus.FAILED,
            TurnStatus.CANCELLED,
        }


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    ALLOWED = "allowed"
    DENIED = "denied"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    ERROR = "error"


# queued may be interrupted if a process exits before it starts; waiting_approval
# may be interrupted because no tool side effect has run yet.  A terminal turn
# never transitions again; recovery/resume must create a new turn instead.
ALLOWED_TRANSITIONS: dict[TurnStatus, frozenset[TurnStatus]] = {
    TurnStatus.QUEUED: frozenset(
        {TurnStatus.RUNNING, TurnStatus.FAILED, TurnStatus.CANCELLED, TurnStatus.INTERRUPTED}
    ),
    TurnStatus.RUNNING: frozenset(
        {
            TurnStatus.WAITING_APPROVAL,
            TurnStatus.COMPLETED,
            TurnStatus.FAILED,
            TurnStatus.CANCELLED,
            TurnStatus.INTERRUPTED,
        }
    ),
    TurnStatus.WAITING_APPROVAL: frozenset(
        {
            TurnStatus.RUNNING,
            TurnStatus.FAILED,
            TurnStatus.CANCELLED,
            TurnStatus.INTERRUPTED,
        }
    ),
    TurnStatus.INTERRUPTED: frozenset(
        {TurnStatus.RUNNING, TurnStatus.FAILED, TurnStatus.CANCELLED}
    ),
    TurnStatus.COMPLETED: frozenset(),
    TurnStatus.FAILED: frozenset(),
    TurnStatus.CANCELLED: frozenset(),
}


def validate_transition(current: TurnStatus, target: TurnStatus) -> None:
    if target not in ALLOWED_TRANSITIONS[current]:
        raise IllegalTransition(
            f"非法 Turn 状态转换: {current.value} -> {target.value}",
            detail={"from": current.value, "to": target.value},
        )


@dataclass(frozen=True)
class SessionRecord:
    session_id: str
    created_at: str
    updated_at: str
    workspace_root: str
    real_workspace_root: str
    security_level: str
    model_label: str
    policy_sha256: str
    config_snapshot: dict[str, Any] = field(default_factory=dict)
    request_id: str | None = None
    status: SessionStatus = SessionStatus.ACTIVE

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "workspace_root": self.workspace_root,
            "real_workspace_root": self.real_workspace_root,
            "security_level": self.security_level,
            "model_label": self.model_label,
            "policy_sha256": self.policy_sha256,
            "config_snapshot": self.config_snapshot,
            "request_id": self.request_id,
            "status": self.status.value,
        }


@dataclass(frozen=True)
class TurnRecord:
    turn_id: str
    session_id: str
    ordinal: int
    request_id: str
    task: str
    status: TurnStatus
    created_at: str
    updated_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error_type: str | None = None
    error_message: str | None = None
    error_detail: dict[str, Any] = field(default_factory=dict)
    cancel_requested: bool = False
    cancel_reason: str | None = None
    cancel_requested_at: str | None = None
    checkpoint_thread_id: str | None = None
    checkpoint_id: str | None = None
    checkpoint_ns: str | None = None
    checkpoint_path: str | None = None
    checkpoint_version: dict[str, Any] = field(default_factory=dict)
    resume_count: int = 0
    runner_pid: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "ordinal": self.ordinal,
            "request_id": self.request_id,
            "task": self.task,
            "status": self.status.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "error_detail": self.error_detail,
            "cancel_requested": self.cancel_requested,
            "cancel_reason": self.cancel_reason,
            "cancel_requested_at": self.cancel_requested_at,
            "checkpoint_thread_id": self.checkpoint_thread_id,
            "checkpoint_id": self.checkpoint_id,
            "checkpoint_ns": self.checkpoint_ns,
            "checkpoint_path": self.checkpoint_path,
            "checkpoint_version": self.checkpoint_version,
            "resume_count": self.resume_count,
            "runner_pid": self.runner_pid,
        }


@dataclass(frozen=True)
class ApprovalRecord:
    approval_id: str
    session_id: str
    turn_id: str
    tool_call_id: str
    tool: str
    args_hash: str
    args_summary: dict[str, Any]
    risk: str
    status: ApprovalStatus
    created_at: str
    expires_at: str | None = None
    resolved_at: str | None = None
    source: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "tool_call_id": self.tool_call_id,
            "tool": self.tool,
            "args_hash": self.args_hash,
            "args_summary": self.args_summary,
            "risk": self.risk,
            "status": self.status.value,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "resolved_at": self.resolved_at,
            "source": self.source,
            "reason": self.reason,
        }
