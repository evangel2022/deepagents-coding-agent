"""Task status machine with explicit, auditable transitions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from dca.multiagent.models import SubTaskStatus, TaskValidationError


@dataclass(frozen=True)
class StatusTransition:
    old: SubTaskStatus
    new: SubTaskStatus
    timestamp: str
    reason: str = ""
    safe_recovery: bool = False
    retry: bool = False


_TRANSITIONS: dict[SubTaskStatus, frozenset[SubTaskStatus]] = {
    SubTaskStatus.PENDING: frozenset(
        {SubTaskStatus.READY, SubTaskStatus.BLOCKED, SubTaskStatus.CANCELLED}
    ),
    SubTaskStatus.READY: frozenset(
        {SubTaskStatus.RUNNING, SubTaskStatus.BLOCKED, SubTaskStatus.CANCELLED}
    ),
    SubTaskStatus.RUNNING: frozenset(
        {
            SubTaskStatus.SUCCEEDED,
            SubTaskStatus.FAILED,
            SubTaskStatus.CANCELLED,
            SubTaskStatus.INTERRUPTED,
            SubTaskStatus.NEEDS_REVIEW,
            SubTaskStatus.PENDING,
        }
    ),
    SubTaskStatus.BLOCKED: frozenset({SubTaskStatus.READY, SubTaskStatus.CANCELLED}),
    SubTaskStatus.INTERRUPTED: frozenset(
        {SubTaskStatus.NEEDS_REVIEW, SubTaskStatus.READY, SubTaskStatus.CANCELLED}
    ),
    SubTaskStatus.NEEDS_REVIEW: frozenset(
        {SubTaskStatus.READY, SubTaskStatus.SUCCEEDED, SubTaskStatus.FAILED}
    ),
    SubTaskStatus.SUCCEEDED: frozenset(),
    SubTaskStatus.FAILED: frozenset({SubTaskStatus.READY}),
    SubTaskStatus.CANCELLED: frozenset(),
}


class TaskStateMachine:
    """Validate and create one task transition.

    The machine deliberately has no side effects; callers persist the
    transition and the corresponding event in one transaction.
    """

    @staticmethod
    def can_transition(
        old: SubTaskStatus,
        new: SubTaskStatus,
        *,
        safe_recovery: bool = False,
        retry: bool = False,
    ) -> bool:
        if old is new:
            return True
        if new not in _TRANSITIONS.get(old, frozenset()):
            return False
        if old is SubTaskStatus.INTERRUPTED and new is SubTaskStatus.READY:
            return safe_recovery
        if new is SubTaskStatus.PENDING:
            return retry
        if old in {SubTaskStatus.FAILED, SubTaskStatus.BLOCKED} and new is SubTaskStatus.READY:
            return retry
        if old is SubTaskStatus.NEEDS_REVIEW and new is SubTaskStatus.SUCCEEDED:
            return safe_recovery
        return True

    @classmethod
    def transition(
        cls,
        old: SubTaskStatus,
        new: SubTaskStatus,
        *,
        reason: str = "",
        safe_recovery: bool = False,
        retry: bool = False,
    ) -> StatusTransition:
        if not cls.can_transition(old, new, safe_recovery=safe_recovery, retry=retry):
            raise TaskValidationError(
                f"非法任务状态转换: {old.value} -> {new.value}" + (f" ({reason})" if reason else "")
            )
        return StatusTransition(
            old=old,
            new=new,
            timestamp=datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            reason=reason,
            safe_recovery=safe_recovery,
            retry=retry,
        )


__all__ = ["StatusTransition", "TaskStateMachine"]
