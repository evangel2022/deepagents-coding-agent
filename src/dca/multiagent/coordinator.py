"""Minimal controlled main-agent coordinator and deterministic decomposition."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from dca.multiagent.models import (
    AgentRole,
    MultiAgentConfig,
    MultiAgentRun,
    SubTask,
    SubTaskEvent,
    SubTaskStatus,
    TaskValidationError,
    validate_tasks,
)
from dca.multiagent.scheduler import SubTaskExecutor, TaskScheduler
from dca.multiagent.state import StatusTransition
from dca.multiagent.store import TaskStore
from dca.services.workspace import WorkspaceService


@dataclass(frozen=True)
class MultiAgentReport:
    task: str
    run: MultiAgentRun
    accepted: bool
    summary: str
    conflicts: tuple[str, ...] = ()
    unverified: tuple[str, ...] = ()

    @property
    def tasks(self) -> tuple[SubTask, ...]:
        return self.run.tasks


def decompose_minimal(
    task: str,
    *,
    allowed_files: Sequence[str] = (),
    max_tasks: int = 8,
) -> list[SubTask]:
    """Create a small, auditable team plan.

    A read-only Research task is always created.  When the caller has an
    explicit write scope, a Coding task, a Test task and a Review task follow in
    dependency order.  There is no speculative parallel write.
    """

    if not task.strip():
        raise TaskValidationError("task 不能为空")
    if len(allowed_files) > 0 and len(allowed_files) > 4:
        raise TaskValidationError("minimal team supports at most 4 write files")
    tasks: list[SubTask] = [
        SubTask(
            task_id="research-1",
            title="Research relevant code",
            objective="Analyze the workspace and report evidence relevant to: " + task,
            task_type="research",
            assigned_agent=AgentRole.RESEARCH,
            allowed_tools=frozenset({"read_file", "search", "codebase"}),
            read_paths=tuple(allowed_files),
        )
    ]
    if allowed_files:
        coding = SubTask(
            task_id="coding-1",
            title="Implement scoped change",
            objective="Implement the requested change only in the authorized write paths.",
            task_type="coding",
            dependencies=("research-1",),
            assigned_agent=AgentRole.CODING,
            allowed_tools=frozenset({"read_file", "search", "codebase", "edit_file"}),
            read_paths=tuple(allowed_files),
            write_paths=tuple(allowed_files),
        )
        tasks.append(coding)
        tests = SubTask(
            task_id="test-1",
            title="Verify the change",
            objective="Run the configured real tests and report actual command evidence.",
            task_type="test",
            dependencies=("coding-1",),
            assigned_agent=AgentRole.TEST,
            allowed_tools=frozenset({"read_file", "search", "codebase", "run_tests"}),
            read_paths=tuple(allowed_files),
        )
        tasks.append(tests)
        tasks.append(
            SubTask(
                task_id="review-1",
                title="Review implementation and evidence",
                objective="Review the actual diff and test evidence; report unresolved risks.",
                task_type="review",
                dependencies=("test-1",),
                assigned_agent=AgentRole.REVIEW,
                allowed_tools=frozenset({"read_file", "search", "codebase"}),
                read_paths=tuple(allowed_files),
            )
        )
    if len(tasks) > max_tasks:
        raise TaskValidationError(f"任务数超过上限 {max_tasks}")
    validate_tasks(tasks, max_tasks=max_tasks)
    return tasks


class MultiAgentCoordinator:
    """Run a decomposed plan, validate evidence, and report unverified work."""

    def __init__(
        self,
        workspace: WorkspaceService,
        executor: SubTaskExecutor,
        *,
        config: MultiAgentConfig | None = None,
        on_event: Callable[[SubTaskEvent], None] | None = None,
        store: TaskStore | None = None,
        plan_id: str = "",
    ) -> None:
        self.workspace = workspace
        self.executor = executor
        self.config = config or MultiAgentConfig()
        self.on_event = on_event
        self.store = store
        self.plan_id = plan_id
        self.scheduler: TaskScheduler | None = None

    def cancel(self) -> bool:
        if self.scheduler is None:
            return False
        self.scheduler.cancel_all()
        return True

    def run(self, task: str, tasks: Sequence[SubTask]) -> MultiAgentReport:
        if self.store is not None and not self.plan_id:
            raise ValueError("使用 TaskStore 时必须提供 plan_id")
        if self.store is not None:
            self.store.save_tasks(tasks, plan_id=self.plan_id)
            self.store.update_plan_status(self.plan_id, "running")

        def persist(task: SubTask, transition: StatusTransition) -> None:
            if self.store is None:
                return
            self.store.update_task_status(
                self.plan_id,
                task.task_id,
                transition.new,
                reason=transition.reason,
                safe_recovery=transition.safe_recovery,
                retry=transition.retry,
                error=task.error,
                error_type=task.error_type,
                result=task.result,
                actual_usage=task.actual_usage,
                verification_evidence=task.verification_evidence,
            )

        scheduler = TaskScheduler(
            list(tasks),
            self.executor,
            config=self.config,
            on_event=self.on_event,
            on_transition=persist,
        )
        self.scheduler = scheduler
        run = scheduler.run()
        conflicts: list[str] = []
        unverified: list[str] = []
        for item in run.tasks:
            if item.is_write:
                for path in item.write_paths:
                    try:
                        resolved = self.workspace.resolve(path)
                    except Exception as exc:  # noqa: BLE001
                        conflicts.append(f"{item.task_id}:{path}: {exc}")
                        continue
                    if not resolved.exists:
                        unverified.append(f"{item.task_id}: 写入目标不存在: {path}")
            if item.status is SubTaskStatus.SUCCEEDED:
                result = item.result
                if result is None:
                    unverified.append(f"{item.task_id}: 缺少结构化结果")
                    continue
                if item.assigned_agent is AgentRole.CODING and not result.files_changed:
                    unverified.append(f"{item.task_id}: 没有实际文件变更")
                if item.assigned_agent is AgentRole.TEST and not result.tests_run:
                    unverified.append(f"{item.task_id}: 没有实际测试命令证据")
            elif item.status in {SubTaskStatus.FAILED, SubTaskStatus.BLOCKED}:
                unverified.append(f"{item.task_id}: {item.error or item.status.value}")
        accepted = run.succeeded and not conflicts and not unverified and bool(run.tasks)
        if self.store is not None:
            if accepted:
                plan_status = "completed"
            elif any(item.status is SubTaskStatus.NEEDS_REVIEW for item in run.tasks):
                plan_status = "needs_review"
            else:
                plan_status = "failed"
            self.store.update_plan_status(self.plan_id, plan_status)
        summary = (
            f"{sum(1 for item in run.tasks if item.status is SubTaskStatus.SUCCEEDED)}/"
            f"{len(run.tasks)} subtasks succeeded"
        )
        return MultiAgentReport(
            task=task,
            run=run,
            accepted=accepted,
            summary=summary,
            conflicts=tuple(conflicts),
            unverified=tuple(unverified),
        )


__all__ = [
    "MultiAgentCoordinator",
    "MultiAgentReport",
    "decompose_minimal",
]
