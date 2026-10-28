"""Structured data for the code-change and verification workflow.

These are plain, JSON-serializable records.  They do not call a model and cannot
mark a command passed unless a real ExecutionService result was recorded.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ReviewSeverity(StrEnum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class VerificationStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    NOT_RUN = "not_run"
    SKIPPED = "skipped"


class WorkflowStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    NEEDS_APPROVAL = "needs_approval"
    CANCELLED = "cancelled"
    ERROR = "error"


class WorkflowStage(StrEnum):
    PLANNING = "planning"
    PLANNED = "planned"
    WAITING_APPROVAL = "waiting_approval"
    MODIFYING = "modifying"
    REVIEWING = "reviewing"
    VERIFYING = "verifying"
    REPAIRING = "repairing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    ERROR = "error"


@dataclass(frozen=True)
class WorkflowProgress:
    stage: WorkflowStage
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "message": self.message,
            "details": self.details,
        }


@dataclass(frozen=True)
class EvidenceRef:
    path: str
    reason: str
    line: int = 0
    snippet: str = ""
    verified: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "reason": self.reason,
            "line": self.line,
            "snippet": self.snippet,
            "verified": self.verified,
        }


@dataclass(frozen=True)
class PlannedChange:
    path: str
    reason: str
    requirement: str
    risk: RiskLevel = RiskLevel.LOW
    symbols: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    approved: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "reason": self.reason,
            "requirement": self.requirement,
            "risk": self.risk.value,
            "symbols": list(self.symbols),
            "tests": list(self.tests),
            "evidence": [item.to_dict() for item in self.evidence],
            "approved": self.approved,
        }


@dataclass(frozen=True)
class TaskPlan:
    task: str
    goal: str
    constraints: tuple[str, ...]
    changes: tuple[PlannedChange, ...]
    evidence: tuple[EvidenceRef, ...]
    verification_commands: tuple[str, ...]
    approvals_required: tuple[str, ...]
    risks: tuple[str, ...]
    read_only_phase: bool = True
    created_at: str = ""

    @property
    def allowed_files(self) -> tuple[str, ...]:
        return tuple(change.path for change in self.changes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "goal": self.goal,
            "constraints": list(self.constraints),
            "changes": [change.to_dict() for change in self.changes],
            "allowed_files": list(self.allowed_files),
            "evidence": [item.to_dict() for item in self.evidence],
            "verification_commands": list(self.verification_commands),
            "approvals_required": list(self.approvals_required),
            "risks": list(self.risks),
            "read_only_phase": self.read_only_phase,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class FileChange:
    path: str
    before_sha256: str | None
    after_sha256: str | None
    diff: str
    added_lines: int
    removed_lines: int
    created: bool
    deleted: bool
    allowed: bool
    planned: bool
    before_text: str | None = field(default=None, repr=False)
    after_text: str | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "before_sha256": self.before_sha256,
            "after_sha256": self.after_sha256,
            "diff": self.diff,
            "added_lines": self.added_lines,
            "removed_lines": self.removed_lines,
            "created": self.created,
            "deleted": self.deleted,
            "allowed": self.allowed,
            "planned": self.planned,
        }


@dataclass(frozen=True)
class ChangeSet:
    changes: tuple[FileChange, ...]
    unplanned: tuple[FileChange, ...]
    dirty_paths: tuple[str, ...]
    allowed_files: tuple[str, ...]
    git_status_before: str
    git_status_after: str
    baseline_at: str
    scope_ok: bool
    scan_truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "changes": [change.to_dict() for change in self.changes],
            "unplanned": [change.to_dict() for change in self.unplanned],
            "dirty_paths": list(self.dirty_paths),
            "allowed_files": list(self.allowed_files),
            "git_status_before": self.git_status_before,
            "git_status_after": self.git_status_after,
            "baseline_at": self.baseline_at,
            "scope_ok": self.scope_ok,
            "scan_truncated": self.scan_truncated,
        }


@dataclass(frozen=True)
class ReviewFinding:
    severity: ReviewSeverity
    rule: str
    path: str
    line: int
    message: str
    evidence: str
    suggestion: str
    blocking: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity.value,
            "rule": self.rule,
            "path": self.path,
            "line": self.line,
            "message": self.message,
            "evidence": self.evidence,
            "suggestion": self.suggestion,
            "blocking": self.blocking,
        }


@dataclass(frozen=True)
class ReviewResult:
    findings: tuple[ReviewFinding, ...]
    blocking: bool
    reviewed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "findings": [finding.to_dict() for finding in self.findings],
            "blocking": self.blocking,
            "reviewed_at": self.reviewed_at,
        }


@dataclass(frozen=True)
class VerificationCommand:
    name: str
    argv: tuple[str, ...]
    timeout_s: float
    required: bool
    reason: str
    approved: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "argv": list(self.argv),
            "timeout_s": self.timeout_s,
            "required": self.required,
            "reason": self.reason,
            "approved": self.approved,
        }


@dataclass(frozen=True)
class VerificationResult:
    name: str
    argv: tuple[str, ...]
    status: VerificationStatus
    exit_code: int | None
    stdout_summary: str
    stderr_summary: str
    duration_ms: int
    reason: str = ""
    timed_out: bool = False
    cancelled: bool = False
    required: bool = True

    @property
    def passed(self) -> bool:
        return self.status is VerificationStatus.PASSED

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "argv": list(self.argv),
            "status": self.status.value,
            "exit_code": self.exit_code,
            "stdout_summary": self.stdout_summary,
            "stderr_summary": self.stderr_summary,
            "duration_ms": self.duration_ms,
            "reason": self.reason,
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "passed": self.passed,
            "required": self.required,
        }


@dataclass(frozen=True)
class RepairAttempt:
    attempt: int
    errors_before: tuple[str, ...]
    changed_files: tuple[str, ...]
    errors_after: tuple[str, ...]
    success: bool
    stopped_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "errors_before": list(self.errors_before),
            "changed_files": list(self.changed_files),
            "errors_after": list(self.errors_after),
            "success": self.success,
            "stopped_reason": self.stopped_reason,
        }


@dataclass(frozen=True)
class RepairRun:
    attempts: tuple[RepairAttempt, ...]
    success: bool
    stopped_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "success": self.success,
            "stopped_reason": self.stopped_reason,
        }


@dataclass(frozen=True)
class ExecutionReport:
    task: str
    plan: TaskPlan | None
    changes: ChangeSet | None
    review: ReviewResult | None
    verification: tuple[VerificationResult, ...]
    repair_run: RepairRun | None
    status: WorkflowStatus
    passed: bool
    unexecuted: tuple[str, ...]
    risks: tuple[str, ...]
    approvals: tuple[str, ...]
    notes: tuple[str, ...]
    generated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "plan": self.plan.to_dict() if self.plan else None,
            "changes": self.changes.to_dict() if self.changes else None,
            "review": self.review.to_dict() if self.review else None,
            "verification": [item.to_dict() for item in self.verification],
            "repair_run": self.repair_run.to_dict() if self.repair_run else None,
            "status": self.status.value,
            "passed": self.passed,
            "unexecuted": list(self.unexecuted),
            "risks": list(self.risks),
            "approvals": list(self.approvals),
            "notes": list(self.notes),
            "generated_at": self.generated_at,
        }
