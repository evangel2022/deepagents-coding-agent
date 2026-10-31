from __future__ import annotations

from pathlib import Path

import pytest
from textual.widgets import Button, DataTable, Static

from dca.multiagent.models import AgentRole, SubTask, SubTaskStatus
from dca.multiagent.store import TaskStore
from dca.multiagent.worktree import WorktreeProfile, WorktreeStatus
from dca.services.workspace import WorkspaceService
from dca.tui.app import DcaTuiApp
from dca.tui.controller import TuiController
from dca.tui.task_monitor import TaskMonitorScreen


def _task(
    task_id: str,
    plan_id: str,
    *,
    role: AgentRole = AgentRole.RESEARCH,
    status: SubTaskStatus = SubTaskStatus.PENDING,
    dependencies: tuple[str, ...] = (),
) -> SubTask:
    return SubTask(
        task_id=task_id,
        plan_id=plan_id,
        title=task_id,
        objective=f"objective {task_id}",
        task_type=role.value,
        assigned_agent=role,
        dependencies=dependencies,
        status=status,
        timeout_s=5,
    )


def _seed(tmp_path: Path) -> tuple[TaskStore, str]:
    store = TaskStore(tmp_path)
    plan = store.create_plan("monitor plan", tmp_path)
    tasks = [
        _task("research-1", plan.plan_id),
        _task(
            "coding-1",
            plan.plan_id,
            role=AgentRole.CODING,
            dependencies=("research-1",),
        ),
        _task(
            "review-1",
            plan.plan_id,
            role=AgentRole.REVIEW,
            dependencies=("coding-1",),
        ),
        _task(
            "test-1",
            plan.plan_id,
            role=AgentRole.TEST,
            dependencies=("coding-1",),
        ),
    ]
    store.save_tasks(tasks, plan_id=plan.plan_id)
    store.save_worktree(
        WorktreeProfile(
            worktree_id="wt-coding-1",
            plan_id=plan.plan_id,
            task_id="coding-1",
            agent_id="coding",
            workspace_path=str(tmp_path / ".dca" / "worktrees" / "coding-1"),
            branch_name="dca/task/coding-1",
            base_commit="a" * 40,
            status=WorktreeStatus.ACTIVE,
            created_at="2026-10-31T00:00:00Z",
            updated_at="2026-10-31T00:00:00Z",
        )
    )
    store.update_task_status(plan.plan_id, "test-1", SubTaskStatus.READY)
    store.update_task_status(plan.plan_id, "test-1", SubTaskStatus.RUNNING)
    store.update_task_status(plan.plan_id, "research-1", SubTaskStatus.READY)
    store.update_task_status(plan.plan_id, "research-1", SubTaskStatus.RUNNING)
    store.update_task_status(plan.plan_id, "research-1", SubTaskStatus.SUCCEEDED)
    store.update_task_status(plan.plan_id, "coding-1", SubTaskStatus.READY)
    store.update_task_status(plan.plan_id, "coding-1", SubTaskStatus.RUNNING)
    store.update_task_status(
        plan.plan_id,
        "coding-1",
        SubTaskStatus.NEEDS_REVIEW,
        error="review required",
        error_type="needs_review",
    )
    return store, plan.plan_id


def test_monitor_data_reads_real_store_registry_and_resources(tmp_path: Path) -> None:
    store, plan_id = _seed(tmp_path)
    controller = TuiController(WorkspaceService(tmp_path), "test:model", max_repairs=0)
    data = controller.monitor_data(plan_id)
    assert data.plan.plan_id == plan_id
    assert len(data.tasks) == 4
    assert any(task.status is SubTaskStatus.RUNNING for task in data.tasks)
    assert any(task.status is SubTaskStatus.NEEDS_REVIEW for task in data.tasks)
    assert data.agents
    assert data.resources.running == 0
    assert any(event.event_type == "task_started" for event in data.events)


@pytest.mark.asyncio
async def test_monitor_screen_displays_plan_tasks_events_and_refresh(tmp_path: Path) -> None:
    store, plan_id = _seed(tmp_path)
    controller = TuiController(WorkspaceService(tmp_path), "test:model", max_repairs=0)
    controller._team_store = store
    # Generate a real ResourceManager event and persist it through the controller.
    with controller.resources.acquire(
        str(tmp_path), write=False, task_id="research-1", plan_id=plan_id
    ):
        pass
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        store.update_task_status(plan_id, "test-1", SubTaskStatus.READY, safe_recovery=True)
        store.update_task_status(plan_id, "test-1", SubTaskStatus.RUNNING)
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/monitor"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, TaskMonitorScreen)
        summary = str(app.screen.query_one("#monitor-summary", Static).render())
        assert plan_id in summary
        assert "total=4" in summary
        assert "running=1" in summary
        assert "needs_review=1" in summary
        table = app.screen.query_one("#monitor-tasks", DataTable)
        assert table.row_count == 4
        assert table.get_row("coding-1")[3] == "research-1"
        assert table.get_row("coding-1")[2] == "needs_review"
        assert "dca/task/coding-1" in str(table.get_row("coding-1")[6])
        app.screen._render_detail(store.get_task(plan_id, "coding-1"))
        await pilot.pause()
        detail = app.screen.query_one("#monitor-detail", Static)
        assert "dca/task/coding-1" in str(detail.render())
        agents = str(app.screen.query_one("#monitor-agents", Static).render())
        assert "coding" in agents
        resources = str(app.screen.query_one("#monitor-resources", Static).render())
        assert "running=0" in resources
        events = app.screen.query_one("#monitor-events")
        assert any("resource_acquired" in str(line) for line in events.lines)

        store.update_task_status(plan_id, "review-1", SubTaskStatus.CANCELLED)
        app.screen.query_one("#monitor-refresh", Button).press()
        await pilot.pause()
        refreshed = str(app.screen.query_one("#monitor-summary", Static).render())
        assert "cancelled" not in refreshed
        assert "needs_review=1" in refreshed
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("ctrl+q")
        await pilot.pause()


def test_monitor_data_database_failure_is_reported(tmp_path: Path) -> None:
    class BrokenStore:
        def list_plans(self, *, limit: int = 50) -> list[object]:
            raise RuntimeError("database unavailable")

        def recover_incomplete_tasks(self) -> object:
            raise RuntimeError("database unavailable")

        def get_plan(self, plan_id: str) -> object:
            raise RuntimeError("database unavailable")

        def list_tasks(self, plan_id: str) -> list[object]:
            raise RuntimeError("database unavailable")

        def list_events(self, **kwargs: object) -> list[object]:
            raise RuntimeError("database unavailable")

    controller = TuiController(WorkspaceService(tmp_path), "test:model", max_repairs=0)
    controller._team_store = BrokenStore()  # type: ignore[assignment]
    with pytest.raises(RuntimeError):
        controller.monitor_plans()
    with pytest.raises(RuntimeError):
        controller.monitor_data("missing")


@pytest.mark.asyncio
async def test_monitor_screen_reports_database_failure(tmp_path: Path) -> None:
    class BrokenStore:
        def list_plans(self, *, limit: int = 50) -> list[object]:
            raise RuntimeError("database unavailable")

        def recover_incomplete_tasks(self) -> object:
            raise RuntimeError("database unavailable")

    controller = TuiController(WorkspaceService(tmp_path), "test:model", max_repairs=0)
    controller._team_store = BrokenStore()  # type: ignore[assignment]
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/monitor"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, TaskMonitorScreen)
        summary = str(app.screen.query_one("#monitor-summary", Static).render())
        assert "database unavailable" in summary
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("ctrl+q")
        await pilot.pause()
