"""TaskMonitorScreen backed by TaskStore, AgentRegistry, and ResourceManager."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, RichLog, Select, Static

from dca.multiagent.models import SubTask, SubTaskStatus
from dca.multiagent.registry import AgentProfile
from dca.multiagent.resources import ResourceSnapshot
from dca.multiagent.store import TaskEventRecord, TaskPlanRecord
from dca.multiagent.worktree import WorktreeProfile

if TYPE_CHECKING:
    from dca.tui.controller import TuiController


@dataclass(frozen=True)
class MonitorSnapshot:
    plan: TaskPlanRecord
    tasks: tuple[SubTask, ...]
    events: tuple[TaskEventRecord, ...]
    agents: tuple[AgentProfile, ...]
    resources: ResourceSnapshot
    worktrees: tuple[WorktreeProfile, ...] = ()


def _count(tasks: tuple[SubTask, ...], status: SubTaskStatus) -> int:
    return sum(1 for task in tasks if task.status is status)


class TaskMonitorScreen(ModalScreen[None]):
    """Read-only monitor: plans, tasks, agents, resources, and persisted events."""

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("r", "refresh", "Refresh"),
    ]

    def __init__(self, controller: TuiController) -> None:
        super().__init__()
        self.controller = controller
        self._plans: list[TaskPlanRecord] = []
        self._tasks: dict[str, SubTask] = {}
        self._worktrees: dict[str, WorktreeProfile] = {}

    def compose(self) -> ComposeResult:
        try:
            self._plans = self.controller.monitor_plans()
            error = ""
        except Exception as exc:  # noqa: BLE001
            self._plans = []
            error = f"{type(exc).__name__}: {exc}"
        options = [(plan.plan_id, plan.plan_id) for plan in self._plans]
        selected = self._plans[0].plan_id if self._plans else Select.NULL
        with Container(id="task-monitor-dialog"):
            yield Static("Task Monitor", id="task-monitor-title")
            yield Select(
                options,
                value=selected,
                allow_blank=True,
                id="monitor-plan",
            )
            if error:
                yield Static(error, id="monitor-summary", markup=False)
            else:
                yield Static("", id="monitor-summary", markup=False)
            with VerticalScroll(id="task-monitor-body"):
                yield DataTable(id="monitor-tasks", cursor_type="row")
                yield Static("", id="monitor-detail", markup=False)
                yield Static("", id="monitor-agents", markup=False)
                yield Static("", id="monitor-resources", markup=False)
                yield RichLog(id="monitor-events", markup=False, max_lines=200)
            with Horizontal(id="task-monitor-buttons"):
                yield Button("Refresh", id="monitor-refresh")
                yield Button("Close", id="monitor-close")

    def on_mount(self) -> None:
        table = self.query_one("#monitor-tasks", DataTable)
        table.add_columns("task", "role", "status", "deps", "agent", "error", "worktree")
        if self._plans:
            self.refresh_data(self._plans[0].plan_id)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "monitor-plan":
            return
        value = event.value
        if value is not None and value is not Select.NULL:
            self.refresh_data(str(value))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "monitor-close":
            self.dismiss(None)
        elif event.button.id == "monitor-refresh":
            self.action_refresh()

    def action_refresh(self) -> None:
        try:
            selected = self.query_one("#monitor-plan", Select).value
        except Exception:  # noqa: BLE001
            selected = None
        if selected is not None and selected is not Select.NULL:
            self.refresh_data(str(selected))

    def action_close(self) -> None:
        self.dismiss(None)

    def refresh_data(self, plan_id: str) -> None:
        try:
            snapshot = self.controller.monitor_data(plan_id)
        except Exception as exc:  # noqa: BLE001
            self.query_one("#monitor-summary", Static).update(f"{type(exc).__name__}: {exc}")
            return
        self._tasks = {task.task_id: task for task in snapshot.tasks}
        self._worktrees = {item.task_id: item for item in snapshot.worktrees}
        self._render_summary(snapshot)
        self._render_tasks(snapshot.tasks)
        self._render_agents(snapshot)
        self._render_resources(snapshot)
        self._render_events(snapshot.events)
        if snapshot.tasks:
            first = snapshot.tasks[0]
            self._render_detail(first)

    def _render_summary(self, snapshot: MonitorSnapshot) -> None:
        tasks = snapshot.tasks
        summary = (
            f"plan={snapshot.plan.plan_id} status={snapshot.plan.status}\n"
            f"objective={snapshot.plan.user_request}\n"
            f"created={snapshot.plan.created_at} total={len(tasks)} "
            f"succeeded={_count(tasks, SubTaskStatus.SUCCEEDED)} "
            f"failed={_count(tasks, SubTaskStatus.FAILED)} "
            f"running={_count(tasks, SubTaskStatus.RUNNING)} "
            f"waiting={_count(tasks, SubTaskStatus.PENDING) + _count(tasks, SubTaskStatus.READY)} "
            f"needs_review={_count(tasks, SubTaskStatus.NEEDS_REVIEW)}"
        )
        self.query_one("#monitor-summary", Static).update(summary)

    def _render_tasks(self, tasks: tuple[SubTask, ...]) -> None:
        table = self.query_one("#monitor-tasks", DataTable)
        table.clear()
        for task in tasks:
            error = task.error.replace("\n", " ")[:60]
            table.add_row(
                task.task_id,
                task.assigned_agent.value,
                task.status.value,
                ",".join(task.dependencies) or "-",
                task.workspace_id or "-",
                error or "-",
                self._worktree_label(task.task_id),
                key=task.task_id,
            )

    def _worktree_label(self, task_id: str) -> str:
        profile = self._worktrees.get(task_id)
        if profile is None:
            return "-"
        return f"{profile.status.value}:{profile.branch_name}"

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        key = event.row_key.value
        if key and key in self._tasks:
            self._render_detail(self._tasks[key])

    def _render_detail(self, task: SubTask) -> None:
        result = task.result
        files = ", ".join(result.files_changed) if result and result.files_changed else "(none)"
        worktree = self._worktrees.get(task.task_id)
        worktree_line = "-"
        if worktree is not None:
            worktree_line = (
                f"{worktree.status.value} path={worktree.workspace_path} "
                f"branch={worktree.branch_name} base={worktree.base_commit} "
                f"error={worktree.last_error or '-'}"
            )
        detail = (
            f"task={task.task_id} status={task.status.value}\n"
            f"objective={task.objective}\n"
            f"role={task.assigned_agent.value} deps={','.join(task.dependencies) or '-'}\n"
            f"started={task.started_at or '-'} finished={task.finished_at or '-'}\n"
            f"files_changed={files}\n"
            f"worktree={worktree_line}\n"
            f"error={task.error or '-'} error_type={task.error_type or '-'}"
        )
        self.query_one("#monitor-detail", Static).update(detail)

    def _render_agents(self, snapshot: MonitorSnapshot) -> None:
        running_by_role: dict[str, list[str]] = {}
        for task in snapshot.tasks:
            if task.status is SubTaskStatus.RUNNING:
                running_by_role.setdefault(task.assigned_agent.value, []).append(task.task_id)
        lines = ["agents:"]
        for agent in snapshot.agents:
            active = ",".join(running_by_role.get(agent.role.value, [])) or "-"
            lines.append(
                f"{agent.agent_id} role={agent.role.value} enabled={agent.enabled} "
                f"read_only={agent.read_only} max={agent.max_concurrency} running={active}"
            )
        self.query_one("#monitor-agents", Static).update("\n".join(lines))

    def _render_resources(self, snapshot: MonitorSnapshot) -> None:
        resource = snapshot.resources
        text = (
            "resources: "
            f"running={resource.running} read={resource.read_running} "
            f"write={resource.write_running} waiting={resource.waiting} "
            f"locked={','.join(resource.locked_workspaces) or '-'} "
            f"limits={resource.max_concurrency}/{resource.max_read_concurrency}/"
            f"{resource.max_write_concurrency}"
        )
        self.query_one("#monitor-resources", Static).update(text)

    def _render_events(self, events: tuple[TaskEventRecord, ...]) -> None:
        log = self.query_one("#monitor-events", RichLog)
        log.clear()
        for event in events[-100:]:
            log.write(
                f"{event.timestamp} {event.event_type} task={event.task_id} "
                f"{event.old_status or '-'}->{event.new_status or '-'} "
                f"{event.payload}"
            )


__all__ = ["MonitorSnapshot", "TaskMonitorScreen"]
