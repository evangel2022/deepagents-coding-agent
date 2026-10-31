from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from dca.multiagent.models import (
    AgentRole,
    SubTask,
    SubTaskResult,
    SubTaskStatus,
    TaskValidationError,
)
from dca.multiagent.scheduler import TaskScheduler
from dca.multiagent.state import TaskStateMachine
from dca.multiagent.store import TaskStore, TaskStoreError


def _task(
    task_id: str = "task-1",
    *,
    role: AgentRole = AgentRole.RESEARCH,
    write: tuple[str, ...] = (),
    plan_id: str = "",
    status: SubTaskStatus = SubTaskStatus.PENDING,
) -> SubTask:
    return SubTask(
        task_id=task_id,
        plan_id=plan_id,
        title=task_id,
        objective=f"objective {task_id}",
        task_type=role.value,
        assigned_agent=role,
        write_paths=write,
        status=status,
        timeout_s=2,
    )


def _new_plan(store: TaskStore, tmp_path: Path, task: SubTask | None = None):
    plan = store.create_plan("test request", tmp_path)
    tasks = [task or _task(plan_id=plan.plan_id)]
    for item in tasks:
        item.plan_id = plan.plan_id
    store.save_tasks(tasks)
    return plan, tasks[0]


def test_initialize_and_reopen(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    assert store.db_path.exists()
    with sqlite3.connect(store.db_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
    reopened = TaskStore(tmp_path)
    assert reopened.list_plans() == []


def test_create_and_read_plan_and_task(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    plan = store.create_plan("do work", tmp_path, metadata={"mode": "test"})
    assert store.get_plan(plan.plan_id).user_request == "do work"
    task = _task(plan_id=plan.plan_id, role=AgentRole.CODING, write=("x.py",))
    task.input_context = "context"
    task.workspace_id = "ws"
    task.timeout_s = 7
    task.estimated_budget = 100
    store.save_task(task)
    loaded = store.get_task(plan.plan_id, "task-1")
    assert loaded.plan_id == plan.plan_id
    assert loaded.assigned_agent is AgentRole.CODING
    assert loaded.write_paths == ("x.py",)
    assert loaded.input_context == "context"
    assert loaded.workspace_id == "ws"
    assert loaded.timeout_s == 7
    assert loaded.estimated_budget == 100
    assert store.list_tasks(plan.plan_id)[0].task_id == "task-1"


def test_status_update_and_event_are_atomic(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    plan, task = _new_plan(store, tmp_path)
    store.update_task_status(plan.plan_id, task.task_id, SubTaskStatus.READY)
    store.update_task_status(
        plan.plan_id,
        task.task_id,
        SubTaskStatus.RUNNING,
        reason="worker",
    )
    transition = store.update_task_status(
        plan.plan_id,
        task.task_id,
        SubTaskStatus.SUCCEEDED,
        result=SubTaskResult(task.task_id, SubTaskStatus.SUCCEEDED, "done"),
    )
    loaded = store.get_task(plan.plan_id, task.task_id)
    assert loaded.status is SubTaskStatus.SUCCEEDED
    assert loaded.result is not None
    assert loaded.result.summary == "done"
    events = store.list_events(plan_id=plan.plan_id, task_id=task.task_id)
    assert events[0].event_type == "task.created"
    assert any(
        event.old_status == "running" and event.new_status == "succeeded" for event in events
    )
    assert transition.old is SubTaskStatus.RUNNING


def test_invalid_transition_rejected_and_no_event(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    plan, task = _new_plan(store, tmp_path)
    before = len(store.list_events(plan_id=plan.plan_id))
    with pytest.raises(TaskValidationError):
        store.update_task_status(plan.plan_id, task.task_id, SubTaskStatus.SUCCEEDED)
    assert store.get_task(plan.plan_id, task.task_id).status is SubTaskStatus.PENDING
    assert len(store.list_events(plan_id=plan.plan_id)) == before


def test_event_queries_include_failure_retry_history(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    plan, task = _new_plan(store, tmp_path)
    store.update_task_status(plan.plan_id, task.task_id, SubTaskStatus.READY)
    store.update_task_status(plan.plan_id, task.task_id, SubTaskStatus.RUNNING)
    store.update_task_status(
        plan.plan_id,
        task.task_id,
        SubTaskStatus.PENDING,
        retry=True,
        reason="retry",
    )
    store.update_task_status(plan.plan_id, task.task_id, SubTaskStatus.READY)
    events = store.list_events(plan_id=plan.plan_id, task_id=task.task_id)
    assert any(event.new_status == "pending" and event.payload.get("retry") for event in events)


def test_concurrent_status_update_has_one_winner(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    plan, task = _new_plan(store, tmp_path, _task(role=AgentRole.CODING, write=("x.py",)))
    store.update_task_status(plan.plan_id, task.task_id, SubTaskStatus.READY)
    store.update_task_status(plan.plan_id, task.task_id, SubTaskStatus.RUNNING)

    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def worker(status: SubTaskStatus, label: str) -> None:
        barrier.wait()
        try:
            store.update_task_status(plan.plan_id, task.task_id, status)
            outcomes.append(label)
        except TaskValidationError:
            pass

    a = threading.Thread(target=worker, args=(SubTaskStatus.SUCCEEDED, "succeeded"))
    b = threading.Thread(target=worker, args=(SubTaskStatus.FAILED, "failed"))
    a.start()
    b.start()
    a.join()
    b.join()
    loaded = store.get_task(plan.plan_id, task.task_id)
    assert loaded.status.value in {"succeeded", "failed"}
    assert len(outcomes) == 1


def test_recovery_running_read_and_write(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = TaskStore(workspace)
    plan = store.create_plan("recover", workspace)
    read_task = _task("read", plan_id=plan.plan_id)
    write_task = _task("write", plan_id=plan.plan_id, role=AgentRole.CODING, write=("x.py",))
    store.save_tasks([read_task, write_task], plan_id=plan.plan_id)
    for task in (read_task, write_task):
        store.update_task_status(plan.plan_id, task.task_id, SubTaskStatus.READY)
        store.update_task_status(plan.plan_id, task.task_id, SubTaskStatus.RUNNING)
    summary = TaskStore(workspace).recover_incomplete_tasks()
    assert "read" in " ".join(summary.interrupted)
    assert any("write" in item for item in summary.needs_review)
    assert store.get_task(plan.plan_id, "read").status is SubTaskStatus.INTERRUPTED
    assert store.get_task(plan.plan_id, "write").status is SubTaskStatus.NEEDS_REVIEW


def test_recovery_preserves_succeeded_cancelled_blocked(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = TaskStore(workspace)
    plan = store.create_plan("recover", workspace)
    tasks = [
        _task("ok", plan_id=plan.plan_id),
        _task("cancelled", plan_id=plan.plan_id),
        _task("blocked", plan_id=plan.plan_id),
    ]
    store.save_tasks(tasks, plan_id=plan.plan_id)
    store.update_task_status(plan.plan_id, "ok", SubTaskStatus.READY)
    store.update_task_status(plan.plan_id, "ok", SubTaskStatus.RUNNING)
    store.update_task_status(plan.plan_id, "ok", SubTaskStatus.SUCCEEDED)
    store.update_task_status(plan.plan_id, "cancelled", SubTaskStatus.CANCELLED)
    store.update_task_status(plan.plan_id, "blocked", SubTaskStatus.BLOCKED)
    store.recover_incomplete_tasks()
    assert store.get_task(plan.plan_id, "ok").status is SubTaskStatus.SUCCEEDED
    assert store.get_task(plan.plan_id, "cancelled").status is SubTaskStatus.CANCELLED
    assert store.get_task(plan.plan_id, "blocked").status is SubTaskStatus.BLOCKED


def test_coordinator_persists_plan_status_and_events(tmp_path: Path) -> None:
    from dataclasses import replace

    from dca.multiagent.coordinator import MultiAgentCoordinator, decompose_minimal
    from dca.services.workspace import WorkspaceService

    store = TaskStore(tmp_path)
    plan = store.create_plan("team", tmp_path)
    tasks = [
        replace(task, plan_id=plan.plan_id)
        for task in decompose_minimal("team")
        if task.task_id == "research-1"
    ]

    def execute(task: SubTask, cancel: threading.Event) -> SubTaskResult:
        del cancel
        return SubTaskResult(task.task_id, SubTaskStatus.SUCCEEDED, "ok")

    report = MultiAgentCoordinator(
        WorkspaceService(tmp_path), execute, store=store, plan_id=plan.plan_id
    ).run("team", tasks)
    assert report.accepted
    assert store.get_plan(plan.plan_id).status == "completed"
    assert any(event.new_status == "succeeded" for event in store.list_events(plan_id=plan.plan_id))


def test_tasks_summary_can_read_persisted_plan(tmp_path: Path) -> None:
    from dca.services.workspace import WorkspaceService
    from dca.tui.controller import TuiController

    store = TaskStore(tmp_path)
    plan = store.create_plan("persisted", tmp_path)
    task = _task(plan_id=plan.plan_id)
    store.save_task(task)
    controller = TuiController(WorkspaceService(tmp_path), "test:model", max_repairs=0)
    summary = controller.team_summary()
    assert plan.plan_id in summary
    assert task.task_id in summary


def test_recovery_preserves_pending_and_ready_plan_status(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = TaskStore(workspace)
    plan = store.create_plan("pending", workspace, status="running")
    pending = _task("pending", plan_id=plan.plan_id)
    ready = _task("ready", plan_id=plan.plan_id)
    store.save_tasks([pending, ready], plan_id=plan.plan_id)
    store.update_task_status(plan.plan_id, "ready", SubTaskStatus.READY)
    store.recover_incomplete_tasks()
    assert store.get_plan(plan.plan_id).status == "running"
    assert store.get_task(plan.plan_id, "pending").status is SubTaskStatus.PENDING
    assert store.get_task(plan.plan_id, "ready").status is SubTaskStatus.READY


def test_plan_and_tasks_survive_reopen(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = TaskStore(workspace)
    plan = store.create_plan("persist", workspace)
    task = _task(plan_id=plan.plan_id, role=AgentRole.CODING, write=("x.py",))
    store.save_task(task)
    reopened = TaskStore(workspace)
    assert reopened.get_plan(plan.plan_id).user_request == "persist"
    assert reopened.get_task(plan.plan_id, task.task_id).write_paths == ("x.py",)


def test_free_text_credentials_are_redacted(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    plan = store.create_plan("use sk-1234567890abcdef and Bearer abcdefgh", tmp_path)
    stored = store.get_plan(plan.plan_id).user_request
    assert "sk-1234567890abcdef" not in stored
    assert "Bearer abcdefgh" not in stored


def test_recovery_missing_workspace_does_not_switch(tmp_path: Path) -> None:
    store_root = tmp_path / "store"
    store_root.mkdir()
    missing = tmp_path / "missing-workspace"
    store = TaskStore(store_root)
    plan = store.create_plan("recover", missing)
    task = _task(plan_id=plan.plan_id)
    store.save_task(task)
    store.update_task_status(plan.plan_id, task.task_id, SubTaskStatus.READY)
    store.update_task_status(plan.plan_id, task.task_id, SubTaskStatus.RUNNING)
    summary = store.recover_incomplete_tasks()
    assert summary.workspace_missing is True
    assert store.get_task(plan.plan_id, task.task_id).status is SubTaskStatus.RUNNING


def test_corrupt_database_is_not_cleared(tmp_path: Path) -> None:
    path = tmp_path / ".dca" / "multiagent.db"
    path.parent.mkdir()
    path.write_bytes(b"not sqlite")
    with pytest.raises(TaskStoreError):
        TaskStore(tmp_path)
    assert path.read_bytes() == b"not sqlite"


def test_persistence_failure_does_not_publish_success(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    plan, task = _new_plan(store, tmp_path)
    store.update_task_status(plan.plan_id, task.task_id, SubTaskStatus.READY)
    store.update_task_status(plan.plan_id, task.task_id, SubTaskStatus.RUNNING)

    def fail_transition(task: SubTask, transition: object) -> None:
        del task, transition
        raise TaskStoreError("database unavailable")

    def execute(task: SubTask, cancel: threading.Event) -> SubTaskResult:
        del cancel
        return SubTaskResult(task.task_id, SubTaskStatus.SUCCEEDED, "done")

    scheduler = TaskScheduler(
        [task],
        execute,
        on_transition=fail_transition,
    )
    with pytest.raises(TaskStoreError):
        scheduler.run()
    assert store.get_task(plan.plan_id, task.task_id).status is SubTaskStatus.RUNNING


def test_state_machine_specific_transitions() -> None:
    assert TaskStateMachine.can_transition(SubTaskStatus.PENDING, SubTaskStatus.READY)
    assert TaskStateMachine.can_transition(SubTaskStatus.READY, SubTaskStatus.RUNNING)
    assert TaskStateMachine.can_transition(SubTaskStatus.RUNNING, SubTaskStatus.INTERRUPTED)
    assert TaskStateMachine.can_transition(
        SubTaskStatus.INTERRUPTED, SubTaskStatus.READY, safe_recovery=True
    )
    assert not TaskStateMachine.can_transition(SubTaskStatus.INTERRUPTED, SubTaskStatus.READY)
    assert TaskStateMachine.can_transition(SubTaskStatus.INTERRUPTED, SubTaskStatus.NEEDS_REVIEW)
    assert not TaskStateMachine.can_transition(SubTaskStatus.FAILED, SubTaskStatus.SUCCEEDED)
    assert not TaskStateMachine.can_transition(SubTaskStatus.CANCELLED, SubTaskStatus.SUCCEEDED)
