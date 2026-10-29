from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from tests.support import AllowAll, ScriptedModel

from dca.cancel import CancelToken
from dca.events import EventBus
from dca.multiagent import (
    AgentRole,
    MultiAgentConfig,
    SubTask,
    SubTaskResult,
    SubTaskStatus,
    TaskConflictError,
    TaskDependencyError,
    TaskValidationError,
    validate_tasks,
)
from dca.multiagent.coordinator import MultiAgentCoordinator, decompose_minimal
from dca.multiagent.executor import SessionSubTaskExecutor
from dca.multiagent.scheduler import TaskScheduler
from dca.services.execution import ExecutionService
from dca.services.permission import PermissionService
from dca.services.policy import Policy
from dca.services.workspace import WorkspaceService
from dca.tools import ToolContext, build_tools


def _task(
    task_id: str,
    *,
    role: AgentRole = AgentRole.RESEARCH,
    deps: tuple[str, ...] = (),
    write: tuple[str, ...] = (),
) -> SubTask:
    return SubTask(
        task_id=task_id,
        title=task_id,
        objective=task_id,
        task_type=role.value,
        assigned_agent=role,
        dependencies=deps,
        write_paths=write,
        timeout_s=2,
    )


def test_task_validation_duplicate_cycle_and_write_conflict() -> None:
    with pytest.raises(TaskValidationError):
        validate_tasks([_task("a"), _task("a")])
    with pytest.raises(TaskDependencyError):
        validate_tasks([_task("a", deps=("b",)), _task("b", deps=("a",))])
    with pytest.raises(TaskConflictError):
        validate_tasks(
            [
                _task("a", role=AgentRole.CODING, write=("x.py",)),
                _task("b", role=AgentRole.CODING, write=("x.py",)),
            ]
        )
    validate_tasks(
        [
            _task("a", role=AgentRole.CODING, write=("x.py",)),
            _task("b", role=AgentRole.CODING, deps=("a",), write=("x.py",)),
        ]
    )


def test_independent_read_tasks_run_in_parallel_with_bound() -> None:
    lock = threading.Lock()
    active = 0
    peak = 0

    def execute(task: SubTask, cancel: threading.Event) -> SubTaskResult:
        nonlocal active, peak
        del cancel
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.15)
        with lock:
            active -= 1
        return SubTaskResult(task.task_id, SubTaskStatus.SUCCEEDED, "ok")

    tasks = [_task(f"r{i}") for i in range(4)]
    run = TaskScheduler(
        tasks,
        execute,
        config=MultiAgentConfig(max_concurrency=2, max_tasks=8),
    ).run()
    assert run.succeeded
    assert peak == 2


def test_dependencies_force_order() -> None:
    started: list[str] = []

    def execute(task: SubTask, cancel: threading.Event) -> SubTaskResult:
        del cancel
        started.append(task.task_id)
        return SubTaskResult(task.task_id, SubTaskStatus.SUCCEEDED, "ok")

    tasks = [
        _task("research"),
        _task("coding", role=AgentRole.CODING, deps=("research",), write=("x.py",)),
        _task("review", role=AgentRole.REVIEW, deps=("coding",)),
    ]
    run = TaskScheduler(tasks, execute).run()
    assert run.succeeded
    assert started == ["research", "coding", "review"]


def test_failed_dependency_blocks_dependents() -> None:
    def execute(task: SubTask, cancel: threading.Event) -> SubTaskResult:
        del cancel
        if task.task_id == "research":
            return SubTaskResult(task.task_id, SubTaskStatus.FAILED, "no")
        return SubTaskResult(task.task_id, SubTaskStatus.SUCCEEDED, "ok")

    tasks = [
        _task("research"),
        _task("coding", role=AgentRole.CODING, deps=("research",), write=("x.py",)),
    ]
    run = TaskScheduler(tasks, execute).run()
    assert run.tasks[0].status is SubTaskStatus.FAILED
    assert run.tasks[1].status is SubTaskStatus.BLOCKED


def test_retryable_failure_is_bounded_and_auth_is_not_retried() -> None:
    attempts: dict[str, int] = {}

    def retryable(task: SubTask, cancel: threading.Event) -> SubTaskResult:
        del cancel
        attempts[task.task_id] = attempts.get(task.task_id, 0) + 1
        if attempts[task.task_id] == 1:
            return SubTaskResult(
                task.task_id,
                SubTaskStatus.FAILED,
                "temporary",
                retryable=True,
                error_type="timeout",
            )
        return SubTaskResult(task.task_id, SubTaskStatus.SUCCEEDED, "ok")

    run = TaskScheduler([_task("r")], retryable, config=MultiAgentConfig(max_retries=1)).run()
    assert run.succeeded
    assert attempts["r"] == 2

    def auth_failure(task: SubTask, cancel: threading.Event) -> SubTaskResult:
        del cancel
        attempts[task.task_id] = attempts.get(task.task_id, 0) + 1
        return SubTaskResult(
            task.task_id,
            SubTaskStatus.FAILED,
            "bad auth",
            retryable=False,
            error_type="authentication_failed",
        )

    attempts.clear()
    run = TaskScheduler([_task("auth")], auth_failure, config=MultiAgentConfig(max_retries=3)).run()
    assert run.tasks[0].status is SubTaskStatus.FAILED
    assert attempts["auth"] == 1


def test_timeout_and_cancel_are_recorded() -> None:
    def slow(task: SubTask, cancel: threading.Event) -> SubTaskResult:
        while not cancel.is_set():
            time.sleep(0.01)
        return SubTaskResult(task.task_id, SubTaskStatus.CANCELLED, "cancelled")

    task = _task("slow")
    task.timeout_s = 0.08
    run = TaskScheduler([task], slow).run()
    assert run.tasks[0].status is SubTaskStatus.CANCELLED
    assert run.tasks[0].error_type == "timeout"


def test_busy_scope_conflict_validation_and_read_only_tools() -> None:
    with pytest.raises(TaskValidationError):
        _task("research", role=AgentRole.RESEARCH, write=("x.py",))
    with pytest.raises(TaskValidationError):
        _task("test", role=AgentRole.TEST, write=("x.py",))
    assert "edit_file" not in {
        tool.name
        for tool in build_tools(
            ToolContext(
                workspace=WorkspaceService(Path.cwd()),
                permission=PermissionService(Policy(), EventBus("t")),
                execution=ExecutionService(Path.cwd()),
                events=EventBus("t"),
                session_id="t",
                cancel_token=CancelToken(),
                allowed_tools=frozenset({"read_file", "search", "codebase"}),
            )
        )
    }


def test_session_executor_coding_returns_real_changes(tmp_path: Path) -> None:
    workspace = WorkspaceService(tmp_path)
    (tmp_path / "x.py").write_text("old\n", encoding="utf-8")
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {
                            "path": "x.py",
                            "mode": "overwrite",
                            "new_string": "new\n",
                        },
                        "id": "c1",
                    }
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    executor = SessionSubTaskExecutor(
        workspace,
        model,
        approval_handler=AllowAll(),
    )
    task = _task("coding", role=AgentRole.CODING, write=("x.py",))
    result = executor(task, threading.Event())
    assert result.status is SubTaskStatus.SUCCEEDED
    assert result.files_changed == ("x.py",)
    assert result.actual_usage["available"] is False
    assert (tmp_path / "x.py").read_text(encoding="utf-8") == "new\n"


def test_research_cannot_modify_real_file(tmp_path: Path) -> None:
    workspace = WorkspaceService(tmp_path)
    (tmp_path / "x.py").write_text("original\n", encoding="utf-8")
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {"path": "x.py", "mode": "overwrite", "new_string": "hacked\n"},
                        "id": "c1",
                    }
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    executor = SessionSubTaskExecutor(workspace, model, approval_handler=AllowAll())
    result = executor(_task("research", role=AgentRole.RESEARCH), threading.Event())
    assert result.status is not SubTaskStatus.SUCCEEDED
    assert (tmp_path / "x.py").read_text(encoding="utf-8") == "original\n"


def test_coordinator_rejects_unverified_team(tmp_path: Path) -> None:
    workspace = WorkspaceService(tmp_path)

    def execute(task: SubTask, cancel: threading.Event) -> SubTaskResult:
        del cancel
        return SubTaskResult(task.task_id, SubTaskStatus.SUCCEEDED, "ok")

    tasks = decompose_minimal("do work", allowed_files=("x.py",))
    report = MultiAgentCoordinator(workspace, execute).run("do work", tasks)
    assert not report.accepted
    assert any("写入目标不存在" in item for item in report.unverified)
