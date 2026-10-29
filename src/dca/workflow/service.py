"""Application-level code-change workflow.

This is deliberately an orchestration layer over the existing Session/Agent
path, not a second LangGraph state machine.  It never treats model text as
verification: every verification result comes from VerificationRunner.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from dca.errors import UsageError
from dca.events.types import utc_now_iso
from dca.services.workspace import WorkspaceService
from dca.session import SessionStatus
from dca.workflow.changeset import ChangeSetManager
from dca.workflow.models import (
    ChangeSet,
    ExecutionReport,
    ReviewResult,
    TaskPlan,
    VerificationCommand,
    VerificationResult,
    VerificationStatus,
    WorkflowProgress,
    WorkflowStage,
    WorkflowStatus,
)
from dca.workflow.planner import TaskPlanner
from dca.workflow.repair import RepairController
from dca.workflow.reviewer import DiffReviewer
from dca.workflow.runner import AgentRunner
from dca.workflow.verification import VerificationRunner, discover_verification_commands


@dataclass(frozen=True)
class WorkflowOptions:
    allowed_files: tuple[str, ...] = ()
    verification_commands: tuple[VerificationCommand, ...] | None = None
    max_repairs: int = 3
    human_approved: bool = False
    budget_chars: int = 12000
    max_files: int = 8


@dataclass
class CodeChangeWorkflow:
    workspace: WorkspaceService
    runner: AgentRunner
    progress: Callable[[WorkflowProgress], None] | None = None
    planner: TaskPlanner = field(init=False)
    reviewer: DiffReviewer = field(init=False)
    verifier: VerificationRunner = field(init=False)

    def __post_init__(self) -> None:
        self.planner = TaskPlanner(self.workspace)
        self.reviewer = DiffReviewer()
        self.verifier = VerificationRunner(self.workspace)

    def _emit(self, stage: WorkflowStage, message: str, **details: object) -> None:
        if self.progress is not None:
            self.progress(WorkflowProgress(stage, message, dict(details)))

    def _finish(self, report: ExecutionReport) -> ExecutionReport:
        stage = {
            WorkflowStatus.PASSED: WorkflowStage.COMPLETED,
            WorkflowStatus.FAILED: WorkflowStage.FAILED,
            WorkflowStatus.NEEDS_APPROVAL: WorkflowStage.WAITING_APPROVAL,
            WorkflowStatus.CANCELLED: WorkflowStage.CANCELLED,
            WorkflowStatus.ERROR: WorkflowStage.ERROR,
        }[report.status]
        self._emit(stage, report.status.value, report_status=report.status.value)
        return report

    def run(self, task: str, options: WorkflowOptions | None = None) -> ExecutionReport:
        options = options or WorkflowOptions()
        if options.max_repairs < 0 or options.max_repairs > 3:
            raise UsageError("max_repairs 必须在 0..3", error_type="invalid_repair_limit")
        if not task.strip():
            raise UsageError("task 不能为空", error_type="empty_task")
        self._emit(WorkflowStage.PLANNING, "analyzing task and repository")
        plan = self.planner.plan(
            task,
            allowed_files=options.allowed_files,
            budget_chars=options.budget_chars,
            max_files=options.max_files,
            verification_names=tuple(
                command.name for command in options.verification_commands or ()
            ),
        )
        self._emit(
            WorkflowStage.PLANNED,
            "plan created",
            files=len(plan.changes),
            risks=len(plan.risks),
        )
        if (
            any(change.risk.value == "high" for change in plan.changes)
            and not options.human_approved
        ):
            return self._finish(
                _report(
                    task,
                    plan,
                    None,
                    None,
                    (),
                    None,
                    WorkflowStatus.NEEDS_APPROVAL,
                    ("high-risk approval required",),
                    plan.risks,
                    plan.approvals_required,
                    ("计划包含高风险修改；未执行 Agent。",),
                )
            )
        changes = ChangeSetManager(self.workspace, plan.allowed_files)
        if changes.dirty_allowed:
            return self._finish(
                _report(
                    task,
                    plan,
                    changes.collect(),
                    None,
                    (),
                    None,
                    WorkflowStatus.NEEDS_APPROVAL,
                    ("dirty targets require human merge",),
                    plan.risks,
                    tuple(f"dirty target: {path}" for path in changes.dirty_allowed),
                    ("目标已有未提交修改；没有自动覆盖、stash、checkout 或 reset。",),
                )
            )
        self._emit(WorkflowStage.MODIFYING, "running agent with write scope")
        agent_task = _task_with_write_targets(task, plan)
        try:
            agent_result = self.runner.run(agent_task, write_scope=changes)
        except Exception as exc:  # noqa: BLE001 - report must not fake success
            current = changes.collect()
            return self._finish(
                _report(
                    task,
                    plan,
                    current,
                    None,
                    (),
                    None,
                    WorkflowStatus.ERROR,
                    ("agent execution error",),
                    plan.risks,
                    (),
                    (f"{type(exc).__name__}: {exc}",),
                )
            )
        current = changes.collect()
        self._emit(WorkflowStage.REVIEWING, "reviewing actual diff")
        review = self.reviewer.review(current, plan)
        if agent_result.status is SessionStatus.CANCELLED:
            return self._finish(
                _report(
                    task,
                    plan,
                    current,
                    review,
                    (),
                    None,
                    WorkflowStatus.CANCELLED,
                    ("agent cancelled",),
                    _review_risks(plan, review),
                    (),
                    (f"agent status={agent_result.status.value}",),
                )
            )
        if agent_result.status is not SessionStatus.COMPLETED:
            return self._finish(
                _report(
                    task,
                    plan,
                    current,
                    review,
                    (),
                    None,
                    WorkflowStatus.FAILED,
                    ("agent did not complete",),
                    plan.risks,
                    (),
                    (f"agent status={agent_result.status.value}",),
                )
            )
        if review.blocking:
            return self._finish(
                _report(
                    task,
                    plan,
                    current,
                    review,
                    (),
                    None,
                    WorkflowStatus.FAILED,
                    ("diff review blocked",),
                    _review_risks(plan, review),
                    (),
                    ("Diff 审查发现阻塞问题；未执行修复循环。",),
                )
            )
        commands = (
            options.verification_commands
            if options.verification_commands is not None
            else discover_verification_commands(self.workspace)
        )
        if not commands:
            return self._finish(
                _report(
                    task,
                    plan,
                    current,
                    review,
                    (),
                    None,
                    WorkflowStatus.FAILED,
                    ("no verification command discovered",),
                    _review_risks(plan, review),
                    (),
                    ("没有执行任何验证命令；不能把修改标记为通过。",),
                )
            )
        self._emit(
            WorkflowStage.VERIFYING,
            "running verification commands",
            commands=len(commands),
        )
        verification = self.verifier.run(commands)
        repair_run = None
        if _has_required_failure(verification) and options.max_repairs > 0:
            self._emit(
                WorkflowStage.REPAIRING,
                "verification failed; starting bounded repair",
                max_repairs=options.max_repairs,
            )
            holder: dict[str, ChangeSet | ReviewResult] = {"changes": current, "review": review}

            def repair(attempt: int, _errors: tuple[str, ...]) -> tuple[str, ...]:
                del attempt
                repaired = self.runner.run(
                    _task_with_write_targets(task, plan),
                    write_scope=changes,
                    feedback=verification,
                )
                if repaired.status is not SessionStatus.COMPLETED:
                    return ()
                latest = changes.collect()
                latest_review = self.reviewer.review(latest, plan)
                holder["changes"] = latest
                holder["review"] = latest_review
                if latest_review.blocking:
                    return ()
                return tuple(change.path for change in latest.changes)

            def verify() -> tuple[VerificationResult, ...]:
                return self.verifier.run(commands)

            repair_run = RepairController(options.max_repairs).run(verification, repair, verify)
            verification = (
                tuple(
                    result
                    for result in verification
                    if result.status is not VerificationStatus.NOT_RUN
                )
                if not repair_run.success
                else verification
            )
            current = holder["changes"] if isinstance(holder["changes"], ChangeSet) else current
            review = holder["review"] if isinstance(holder["review"], ReviewResult) else review
            if repair_run.success:
                # Re-run after the final repair so the report contains the
                # actual post-repair result, not the pre-repair tuple.
                verification = self.verifier.run(commands)
                current = changes.collect()
                review = self.reviewer.review(current, plan)
            else:
                verification = self.verifier.run(commands)
                current = changes.collect()
                review = self.reviewer.review(current, plan)
        unexecuted = tuple(
            f"verification:{result.name}"
            for result in verification
            if result.status in {VerificationStatus.NOT_RUN, VerificationStatus.SKIPPED}
        )
        if not current.changes:
            unexecuted = (*unexecuted, "no file changes detected")
        blocking_review = review.blocking
        required_ok = bool(verification) and all(
            result.status is VerificationStatus.PASSED for result in verification if result.required
        )
        passed = (
            current.scope_ok
            and not blocking_review
            and bool(current.changes)
            and required_ok
            and not unexecuted
            and (repair_run is None or repair_run.success)
        )
        status = WorkflowStatus.PASSED if passed else WorkflowStatus.FAILED
        notes = [
            f"agent status={agent_result.status.value}",
            f"changed files={len(current.changes)}",
            f"verification commands={len(verification)}",
        ]
        if repair_run is not None:
            notes.append(
                f"repair attempts={len(repair_run.attempts)} stopped={repair_run.stopped_reason}"
            )
        return self._finish(
            _report(
                task,
                plan,
                current,
                review,
                verification,
                repair_run,
                status,
                unexecuted,
                _review_risks(plan, review),
                (),
                tuple(notes),
                passed=passed,
            )
        )

    def _report(self, *args: object, **kwargs: object) -> ExecutionReport:
        # Kept as a method to make subclass/test injection straightforward.
        return _report(*args, **kwargs)  # type: ignore[arg-type]


def _report(
    task: str,
    plan: TaskPlan,
    changes: ChangeSet | None,
    review: ReviewResult | None,
    verification: Sequence[VerificationResult],
    repair_run: object,
    status: WorkflowStatus,
    unexecuted: Sequence[str],
    risks: Sequence[str],
    approvals: Sequence[str],
    notes: Sequence[str],
    *,
    passed: bool = False,
) -> ExecutionReport:
    return ExecutionReport(
        task=task,
        plan=plan,
        changes=changes,
        review=review,
        verification=tuple(verification),
        repair_run=repair_run if repair_run is not None else None,  # type: ignore[arg-type]
        status=status,
        passed=passed,
        unexecuted=tuple(unexecuted),
        risks=tuple(risks),
        approvals=tuple(approvals),
        notes=tuple(notes),
        generated_at=utc_now_iso(),
    )


def _task_with_write_targets(task: str, plan: TaskPlan) -> str:
    paths = tuple(change.path for change in plan.changes)
    if not paths:
        return task
    targets = ", ".join(paths)
    return (
        task
        + "\n\n## Authorized write scope (enforced outside the model)\n"
        + f"Only these workspace-relative paths may be created or modified: {targets}.\n"
        + "Use edit_file with one of these paths; do not write any other file."
    )


def _has_required_failure(results: Sequence[VerificationResult]) -> bool:
    return any(
        result.required and result.status is not VerificationStatus.PASSED for result in results
    )


def _review_risks(plan: TaskPlan, review: ReviewResult) -> tuple[str, ...]:
    values = list(plan.risks)
    values.extend(
        f"{finding.rule}: {finding.path}:{finding.line}"
        for finding in review.findings
        if finding.severity.value in {"high", "critical"}
    )
    return tuple(dict.fromkeys(values))
