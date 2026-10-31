"""Structured multi-agent task models.

The scheduler and executors are deliberately separate from the Agent kernel:
subagents are real Session/AgentAdapter runs, but their scopes and dependency
state are explicit records rather than hidden prompt prose.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any


class SubTaskStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    BLOCKED = "blocked"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    NEEDS_REVIEW = "needs_review"


class AgentRole(StrEnum):
    RESEARCH = "research"
    CODING = "coding"
    TEST = "test"
    REVIEW = "review"
    MAIN = "main"


ROLE_TOOLS: dict[AgentRole, frozenset[str]] = {
    AgentRole.RESEARCH: frozenset({"read_file", "search", "codebase"}),
    AgentRole.CODING: frozenset({"read_file", "search", "codebase", "edit_file"}),
    AgentRole.TEST: frozenset({"read_file", "search", "codebase", "run_tests"}),
    AgentRole.REVIEW: frozenset({"read_file", "search", "codebase"}),
    AgentRole.MAIN: frozenset({"read_file", "search", "codebase", "edit_file"}),
}


class MultiAgentError(Exception):
    pass


class TaskValidationError(MultiAgentError):
    pass


class TaskDependencyError(TaskValidationError):
    pass


class TaskConflictError(TaskValidationError):
    pass


@dataclass
class SubTask:
    task_id: str
    title: str
    objective: str
    task_type: str
    plan_id: str = ""
    parent_task_id: str = ""
    input_context: str = ""
    dependencies: tuple[str, ...] = ()
    assigned_agent: AgentRole = AgentRole.RESEARCH
    allowed_tools: frozenset[str] = frozenset()
    workspace_id: str = ""
    read_paths: tuple[str, ...] = ()
    write_paths: tuple[str, ...] = ()
    status: SubTaskStatus = SubTaskStatus.PENDING
    attempt_count: int = 0
    timeout_s: float = 120.0
    estimated_budget: int = 0
    actual_usage: dict[str, Any] = field(default_factory=dict)
    result: SubTaskResult | None = None
    error: str = ""
    error_type: str = ""
    verification_evidence: tuple[str, ...] = ()
    created_at: str = ""
    started_at: str = ""
    finished_at: str = ""
    updated_at: str = ""

    def __post_init__(self) -> None:
        if not self.task_id or not self.task_id.strip():
            raise TaskValidationError("task_id 不能为空")
        if not self.title.strip():
            raise TaskValidationError(f"任务 {self.task_id} 缺少 title")
        if not self.objective.strip():
            raise TaskValidationError(f"任务 {self.task_id} 缺少 objective")
        if self.status not in set(SubTaskStatus):
            raise TaskValidationError(f"非法任务状态: {self.status}")
        if self.timeout_s <= 0:
            raise TaskValidationError(f"任务 {self.task_id} timeout 必须 > 0")
        if self.attempt_count < 0:
            raise TaskValidationError("attempt_count 不能为负数")
        if self.assigned_agent not in ROLE_TOOLS:
            raise TaskValidationError(f"未知 Agent 角色: {self.assigned_agent}")
        if self.assigned_agent in {AgentRole.RESEARCH, AgentRole.REVIEW} and self.write_paths:
            raise TaskValidationError(
                f"{self.assigned_agent.value} 任务不能声明 write_paths: {self.task_id}"
            )
        if self.write_paths and self.assigned_agent is not AgentRole.CODING:
            raise TaskValidationError(f"只有 coding 任务可以写文件: {self.task_id}")
        if self.allowed_tools and not self.allowed_tools.issubset(ROLE_TOOLS[self.assigned_agent]):
            extra = self.allowed_tools - ROLE_TOOLS[self.assigned_agent]
            raise TaskValidationError(
                f"{self.task_id} 的 allowed_tools 超出角色权限: {sorted(extra)}"
            )

    @property
    def is_write(self) -> bool:
        return bool(self.write_paths)

    def public(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "plan_id": self.plan_id,
            "parent_task_id": self.parent_task_id,
            "title": self.title,
            "objective": self.objective,
            "task_type": self.task_type,
            "assigned_agent": self.assigned_agent.value,
            "status": self.status.value,
            "dependencies": list(self.dependencies),
            "write_paths": list(self.write_paths),
            "attempt_count": self.attempt_count,
            "error": self.error,
            "verification_evidence": list(self.verification_evidence),
            "actual_usage": self.actual_usage,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class SubTaskResult:
    task_id: str
    status: SubTaskStatus
    summary: str
    files_changed: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    tests_run: tuple[str, ...] = ()
    tests_passed: int = 0
    tests_failed: int = 0
    unresolved_issues: tuple[str, ...] = ()
    actual_usage: dict[str, Any] = field(default_factory=dict)
    elapsed_s: float = 0.0
    retryable: bool = False
    error_type: str = ""
    error: str = ""

    @property
    def succeeded(self) -> bool:
        return self.status is SubTaskStatus.SUCCEEDED

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status.value,
            "summary": self.summary,
            "files_changed": list(self.files_changed),
            "evidence": list(self.evidence),
            "tests_run": list(self.tests_run),
            "tests_passed": self.tests_passed,
            "tests_failed": self.tests_failed,
            "unresolved_issues": list(self.unresolved_issues),
            "actual_usage": self.actual_usage,
            "elapsed_s": self.elapsed_s,
            "retryable": self.retryable,
            "error_type": self.error_type,
            "error": self.error,
        }


@dataclass(frozen=True)
class SubTaskEvent:
    task_id: str
    status: SubTaskStatus
    message: str
    attempt: int = 0
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MultiAgentConfig:
    max_concurrency: int = 2
    max_write_concurrency: int = 1
    max_retries: int = 1
    max_tasks: int = 8
    task_timeout_s: float = 120.0
    total_timeout_s: float = 600.0
    max_total_calls: int = 24

    def validate(self) -> None:
        if not 1 <= self.max_concurrency <= 8:
            raise TaskValidationError("max_concurrency 必须在 1..8")
        if self.max_write_concurrency != 1:
            raise TaskValidationError("共享工作区只允许写并发 1")
        if not 0 <= self.max_retries <= 3:
            raise TaskValidationError("max_retries 必须在 0..3")
        if not 1 <= self.max_tasks <= 32:
            raise TaskValidationError("max_tasks 必须在 1..32")


@dataclass(frozen=True)
class MultiAgentRun:
    tasks: tuple[SubTask, ...]
    events: tuple[SubTaskEvent, ...] = ()
    cancelled: bool = False

    @property
    def succeeded(self) -> bool:
        return bool(self.tasks) and all(
            task.status is SubTaskStatus.SUCCEEDED for task in self.tasks
        )


def validate_tasks(tasks: list[SubTask], *, max_tasks: int = 8) -> None:
    if not tasks:
        raise TaskValidationError("没有子任务")
    if len(tasks) > max_tasks:
        raise TaskValidationError(f"子任务数超过上限 {max_tasks}")
    ids = [task.task_id for task in tasks]
    if len(ids) != len(set(ids)):
        raise TaskValidationError("task_id 重复")
    known = set(ids)
    for task in tasks:
        for dep in task.dependencies:
            if dep not in known:
                raise TaskDependencyError(f"{task.task_id} 依赖不存在的任务 {dep}")
            if dep == task.task_id:
                raise TaskDependencyError(f"{task.task_id} 不能依赖自身")
        if task.parent_task_id and task.parent_task_id not in known:
            raise TaskDependencyError(
                f"{task.task_id} 的 parent_task_id 不存在: {task.parent_task_id}"
            )
    # DFS cycle detection.
    state: dict[str, int] = {}

    def visit(task_id: str) -> None:
        if state.get(task_id) == 1:
            raise TaskDependencyError(f"检测到循环依赖: {task_id}")
        if state.get(task_id) == 2:
            return
        state[task_id] = 1
        task = next(item for item in tasks if item.task_id == task_id)
        for dep in task.dependencies:
            visit(dep)
        state[task_id] = 2

    for task in tasks:
        visit(task.task_id)
    # Shared-workspace writes must be explicitly dependent, otherwise the
    # scheduler could not prove which result wins.
    writes = [task for task in tasks if task.is_write]
    for index, first in enumerate(writes):
        first_paths = set(first.write_paths)
        for second in writes[index + 1 :]:
            if not first_paths.intersection(second.write_paths):
                continue
            if second.task_id in _transitive_deps(first, set()) or first.task_id in (
                _transitive_deps(second, set())
            ):
                continue
            raise TaskConflictError(
                f"写任务 {first.task_id} 与 {second.task_id} 共享文件但无依赖关系"
            )


def _transitive_deps(task: SubTask, seen: set[str]) -> set[str]:
    result: set[str] = set()
    for dep in task.dependencies:
        if dep in seen:
            continue
        seen.add(dep)
        result.add(dep)
    return result


def normalize_paths(paths: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    result: list[str] = []
    for path in paths:
        value = os.path.normpath(path).replace("\\", "/")
        if value.startswith("../") or value == ".." or os.path.isabs(value):
            raise TaskValidationError(f"子任务路径必须是工作区相对路径: {path}")
        result.append(value)
    return tuple(sorted(dict.fromkeys(result)))


def replace_status(task: SubTask, status: SubTaskStatus) -> SubTask:
    return replace(task, status=status)


__all__ = [
    "AgentRole",
    "MultiAgentConfig",
    "MultiAgentError",
    "MultiAgentRun",
    "ROLE_TOOLS",
    "SubTask",
    "SubTaskEvent",
    "SubTaskResult",
    "SubTaskStatus",
    "TaskConflictError",
    "TaskDependencyError",
    "TaskValidationError",
    "normalize_paths",
    "validate_tasks",
]
