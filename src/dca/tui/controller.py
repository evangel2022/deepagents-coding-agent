"""TUI controller: owns session state and calls the existing workflow kernel.

This layer deliberately does not duplicate planning, tool execution, approval,
or verification.  It only creates the same ``CodeChangeWorkflow`` used by the
one-shot CLI and adapts its progress/events for the terminal UI.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import Any

from langchain_core.language_models import BaseChatModel

from dca.config import DEFAULT_MAX_STEPS, DEFAULT_SESSION_TIMEOUT_S
from dca.errors import DcaError, UsageError
from dca.model_config import (
    PROVIDER_LABELS,
    ModelConfigError,
    ModelConfigService,
    workspace_config_path,
)
from dca.multiagent import MultiAgentConfig, SubTaskEvent
from dca.multiagent.coordinator import (
    MultiAgentCoordinator,
    MultiAgentReport,
    decompose_minimal,
)
from dca.multiagent.executor import SessionSubTaskExecutor
from dca.multiagent.registry import AgentRegistry, default_registry
from dca.multiagent.resources import ResourceManager
from dca.multiagent.store import RecoverySummary, TaskPlanRecord, TaskStore
from dca.multiagent.worktree import WorktreeManager
from dca.services.permission import ApprovalHandler
from dca.services.policy import Policy, PolicyError
from dca.services.workspace import WorkspaceService
from dca.session import SessionConfig, SessionService
from dca.tui.events import TuiEvent, TuiEventKind, TuiEventSink
from dca.tui.task_monitor import MonitorSnapshot
from dca.workflow import (
    CodeChangeWorkflow,
    DiffReviewer,
    ExecutionReport,
    ReviewResult,
    SessionAgentRunner,
    WorkflowOptions,
)
from dca.workspace_state import WorkspaceManager


@dataclass(frozen=True)
class TuiSnapshot:
    workspace: str
    session_id: str
    model: str
    state: str
    permission: str
    busy: bool


class TuiController:
    def __init__(
        self,
        workspace: WorkspaceService,
        model: str | BaseChatModel | None,
        *,
        read_only: bool = False,
        allowed_files: Sequence[str] = (),
        max_repairs: int = 1,
        max_steps: int = DEFAULT_MAX_STEPS,
        session_timeout_s: float = DEFAULT_SESSION_TIMEOUT_S,
        approval_timeout_s: float = 600.0,
        model_config: ModelConfigService | None = None,
        active_profile: str = "",
        startup_note: str = "",
        workspace_manager: WorkspaceManager | None = None,
    ) -> None:
        self.workspace = workspace
        self.workspace_manager = workspace_manager or WorkspaceManager(workspace)
        self.workspace_config_error = self.workspace_manager.config_error
        self.model = model
        self.model_config = model_config
        self.active_profile = active_profile
        self.startup_note = startup_note
        self._model_display: str | None = None
        if model_config is not None and active_profile:
            try:
                profile = model_config.get_profile(active_profile)
            except ModelConfigError:
                pass
            else:
                self._model_display = f"{profile.provider}:{profile.model_name}"
        self.read_only = read_only
        self.allowed_files = tuple(allowed_files)
        self.max_repairs = max_repairs
        self.max_steps = max_steps
        self.session_timeout_s = session_timeout_s
        self.approval_timeout_s = approval_timeout_s
        self.lifecycle = SessionService(workspace.root)
        self.last_report: ExecutionReport | None = None
        self.last_review: ReviewResult | None = None
        self.last_team: MultiAgentReport | None = None
        self._team_coordinator: MultiAgentCoordinator | None = None
        self._team_store: TaskStore | None = None
        self._worktree_manager: WorktreeManager | None = None
        self.agent_registry: AgentRegistry = default_registry()
        self.resources = ResourceManager(
            max_concurrency=2,
            max_read_concurrency=2,
            max_write_concurrency=1,
            on_event=self._on_resource_event,
        )
        self._busy = False
        self._state = "idle"
        self._event_handler: Callable[[TuiEvent], None] | None = None
        self._approval_handler: ApprovalHandler | None = None
        self.events = TuiEventSink(self._dispatch)

    def set_event_handler(self, handler: Callable[[TuiEvent], None]) -> None:
        self._event_handler = handler

    def set_approval_handler(self, handler: ApprovalHandler) -> None:
        self._approval_handler = handler

    def add_allowed_file(self, path: str) -> str:
        """Add one explicit user-approved write target for subsequent tasks."""
        if self._busy:
            raise UsageError("任务执行中不能修改写入范围", error_type="busy")
        resolved = self.workspace.resolve(path)
        if resolved.protected_rule is not None:
            raise UsageError(
                f"受保护路径不能加入写入范围: {resolved.relative}",
                error_type="protected_path",
            )
        if resolved.logical.exists() and resolved.logical.is_dir():
            raise UsageError("写入范围必须是文件，不是目录", error_type="target_is_directory")
        if resolved.relative not in self.allowed_files:
            self.allowed_files = (*self.allowed_files, resolved.relative)
        return resolved.relative

    def workspace_entries(self) -> list[dict[str, Any]]:
        return [
            {"path": path, "current": path == str(self.workspace.root)}
            for path in self.workspace_manager.recent
        ]

    def validate_workspace(self, path: str, *, create: bool = False) -> dict[str, Any]:
        return self.workspace_manager.validate_candidate(path, create=create).to_dict()

    def switch_workspace(self, path: str, *, create: bool = False) -> str:
        """Validate and atomically switch the runtime workspace.

        The old workspace stays active if validation, state persistence, or
        SessionService construction fails.
        """
        if self._busy:
            raise UsageError("任务执行中不能切换工作区；先取消或等待完成", error_type="busy")
        candidate = self.workspace_manager.validate_candidate(path, create=create)
        next_lifecycle = SessionService(candidate.root)
        candidate = self.workspace_manager.switch(path, create=create)
        self.workspace = self.workspace_manager.current
        self.lifecycle = next_lifecycle
        self._team_store = None
        self._worktree_manager = None
        if self.model_config is not None:
            source = self.model_config.store.path
            target = workspace_config_path(self.workspace.root)
            if source.exists() and source != target and not target.exists():
                with suppress(OSError):
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
        self.allowed_files = ()
        self.last_report = None
        self.last_review = None
        self.events.last_diffs.clear()
        self.events.session_id = ""
        self.events.turn_id = ""
        self._state = "idle"
        self._dispatch(TuiEvent(TuiEventKind.STATUS, f"workspace: {self.workspace.root}"))
        return str(candidate.root)

    def _dispatch(self, event: TuiEvent) -> None:
        if self._event_handler is not None:
            self._event_handler(event)

    def apply_profile(self, name: str) -> None:
        """Create and activate a real model instance from a persisted profile.

        The old model stays in place if construction fails.
        """
        if self._busy:
            raise UsageError("任务执行中不能切换模型", error_type="busy")
        if self.model_config is None:
            raise ModelConfigError("模型配置服务不可用", error_type="model_config_unavailable")
        model = self.model_config.create_model(name)
        profile = self.model_config.get_profile(name)
        self.model = model
        self.active_profile = name
        self._model_display = f"{profile.provider}:{profile.model_name}"
        self._state = "idle"
        self._dispatch(TuiEvent(TuiEventKind.STATUS, f"active profile: {name}"))

    def model_entries(self) -> list[dict[str, Any]]:
        """Return non-secret rows for the TUI model menu."""
        if self.model_config is None:
            return []
        config = self.model_config.load()
        snapshot = self.model_config.snapshot()
        profiles = snapshot.get("profiles", {})
        entries: list[dict[str, Any]] = []
        for name, profile in config.profiles.items():
            public = profiles.get(name, {}) if isinstance(profiles, dict) else {}
            entries.append(
                {
                    "name": name,
                    "provider": profile.provider,
                    "provider_label": PROVIDER_LABELS.get(profile.provider, profile.provider),
                    "model_name": profile.model_name,
                    "has_api_key": bool(public.get("has_api_key", False)),
                    "active": name == config.active_profile,
                    "current": name == self.active_profile,
                }
            )
        return entries

    def select_model(self, selector: str) -> str:
        """Switch to a persisted profile by name or provider:model selector.

        This creates a real model instance; it never just changes a display string.
        """
        if self._busy:
            raise UsageError("任务执行中不能切换模型", error_type="busy")
        if self.model_config is None:
            raise ModelConfigError("模型配置服务不可用", error_type="model_config_unavailable")
        value = selector.strip()
        if not value:
            raise UsageError("模型选择不能为空", error_type="empty_model")
        config = self.model_config.load()
        target = value if value in config.profiles else ""
        if not target and ":" in value:
            matches = [
                name
                for name, profile in config.profiles.items()
                if f"{profile.provider}:{profile.model_name}" == value
            ]
            if len(matches) == 1:
                target = matches[0]
            elif len(matches) > 1:
                raise ModelConfigError(
                    f"选择器 {value!r} 对应多个 profile，请使用 profile 名",
                    error_type="ambiguous_model",
                )
        if not target:
            raise ModelConfigError(
                f"没有匹配的模型 profile: {value!r}；请先用 /settings 配置",
                error_type="profile_not_found",
            )
        self.apply_profile(target)
        self.model_config.set_active(target)
        self.active_profile = target
        return target

    def settings_snapshot(self) -> dict[str, object]:
        if self.model_config is None:
            return {"active_profile": "", "profiles": {}, "config_path": ""}
        return self.model_config.snapshot()

    def test_connection(self, profile_name: str | None = None) -> dict[str, object]:
        if self.model_config is None:
            raise ModelConfigError("模型配置服务不可用", error_type="model_config_unavailable")
        return self.model_config.test_connection(profile_name or self.active_profile or None)

    @property
    def model_label(self) -> str:
        if self._model_display:
            return self._model_display
        value = self.model
        if value is None:
            return "unconfigured"
        if isinstance(value, str):
            return value
        return f"{type(value).__name__} (test/runtime object)"

    @property
    def session_id(self) -> str:
        return self.events.session_id or "-"

    @property
    def turn_id(self) -> str:
        return self.events.turn_id or "-"

    @property
    def state(self) -> str:
        return self._state

    @property
    def busy(self) -> bool:
        return self._busy

    def set_state(self, state: str) -> None:
        self._state = state

    def snapshot(self) -> TuiSnapshot:
        permission = "L1 strict-approval"
        if self.read_only:
            permission += " / read-only"
        return TuiSnapshot(
            workspace=str(self.workspace.root),
            session_id=self.session_id,
            model=self.model_label,
            state=self._state,
            permission=permission,
            busy=self._busy,
        )

    def permissions(self) -> str:
        lines = [
            f"workspace={self.workspace.root}",
            "security_level=L1 strict-approval",
            "file_writes=ASK via PermissionService",
            "commands=ASK unless exact allowlist",
            "approval_timeout_s=" + str(self.approval_timeout_s),
        ]
        lines.append("read_only=" + str(self.read_only).lower())
        try:
            policy = Policy.load(self.workspace.root)
        except PolicyError as exc:
            lines.append(f"policy_error={exc}")
            return "\n".join(lines)
        lines.append(f"allow_commands={len(policy.allow_commands)}")
        lines.append("allow_shell=" + str(policy.allow_shell).lower())
        lines.append("allow_network=" + str(policy.allow_network).lower())
        return "\n".join(lines)

    def run_task(self, task: str) -> ExecutionReport:
        if not task.strip():
            raise UsageError("task 不能为空", error_type="empty_task")
        if self.model is None:
            raise UsageError(
                "模型未配置；使用 /model <provider:model> 或启动时 --model",
                error_type="missing_model",
            )
        self._busy = True
        self._state = "starting"
        self.last_report = None
        self.last_review = None
        self.events.last_diffs.clear()
        self.events.turn_id = ""
        self.events.session_id = ""
        base = SessionConfig(
            task=task,
            workspace_root=self.workspace.root,
            model=self.model,
            max_steps=self.max_steps,
            session_timeout_s=self.session_timeout_s,
            approval_timeout_s=self.approval_timeout_s,
            read_only=self.read_only,
            interactive=True,
            approval_handler=self._approval_handler,
            event_subscriber=self.events.on_dca_event,
            assistant_delta=self.events.on_assistant_delta,
            lifecycle=self.lifecycle,
        )
        try:
            workflow = CodeChangeWorkflow(
                self.workspace,
                SessionAgentRunner(base),
                progress=self.events.on_workflow_progress,
            )
            report = workflow.run(
                task,
                WorkflowOptions(
                    allowed_files=self.allowed_files,
                    max_repairs=self.max_repairs,
                ),
            )
            self.last_report = report
            self._state = report.status.value
            return report
        except Exception as exc:
            self._state = "error"
            raise exc
        finally:
            self._busy = False

    def _on_resource_event(self, event: object) -> None:
        store = self._team_store
        if store is None:
            return
        plan_id = getattr(event, "plan_id", "")
        task_id = getattr(event, "task_id", "")
        if not plan_id or not task_id:
            return
        store.append_event(
            plan_id=plan_id,
            task_id=task_id,
            event_type=str(getattr(event, "event_type", "resource_event")),
            payload={
                "agent_id": getattr(event, "agent_id", ""),
                "workspace_id": getattr(event, "workspace_id", ""),
                "write": bool(getattr(event, "write", False)),
                "timestamp": getattr(event, "timestamp", ""),
                "detail": getattr(event, "payload", {}),
            },
        )

    def monitor_plans(self) -> list[TaskPlanRecord]:
        return self._get_team_store().list_plans(limit=100)

    def monitor_data(self, plan_id: str) -> MonitorSnapshot:
        store = self._get_team_store()
        return MonitorSnapshot(
            plan=store.get_plan(plan_id),
            tasks=tuple(store.list_tasks(plan_id)),
            events=tuple(store.list_events(plan_id=plan_id, limit=200)),
            agents=self.agent_registry.available(),
            resources=self.resources.snapshot(),
            worktrees=tuple(store.list_worktrees(plan_id=plan_id)),
        )

    def recovery_summary(self) -> RecoverySummary:
        return self._get_team_store().recover_incomplete_tasks()

    def _get_team_store(self) -> TaskStore:
        if self._team_store is None:
            self._team_store = TaskStore(self.workspace.root)
        return self._team_store

    def run_team(self, task: str) -> MultiAgentReport:
        if not task.strip():
            raise UsageError("task 不能为空", error_type="empty_task")
        if self.model is None:
            raise UsageError(
                "模型未配置；使用 /model <provider:model> 或启动时 --model",
                error_type="missing_model",
            )
        if self._busy:
            raise UsageError("任务执行中不能启动多 Agent 任务", error_type="busy")
        self._busy = True
        self._state = "team_starting"
        plan = None
        store = None
        try:
            store = self._get_team_store()
            plan = store.create_plan(task, self.workspace.root)
            tasks = [
                replace(task_item, plan_id=plan.plan_id)
                for task_item in decompose_minimal(task, allowed_files=self.allowed_files)
            ]
            worktree_manager = None
            if self.allowed_files:
                worktree_manager = WorktreeManager(
                    self.workspace.root,
                    store,
                    baseline_required_paths=("src/dca/multiagent/worktree.py",),
                )
                self._worktree_manager = worktree_manager
            executor = SessionSubTaskExecutor(
                self.workspace,
                self.model,
                approval_handler=self._approval_handler,
                model_label=self.model_label,
                registry=self.agent_registry,
                resources=self.resources,
                worktree_manager=worktree_manager,
            )

            def on_task_event(event: SubTaskEvent) -> None:
                self._dispatch(
                    TuiEvent(
                        TuiEventKind.STATUS,
                        f"[team] {event.task_id} {event.status.value}",
                        details={
                            "state": event.status.value,
                            "task_id": event.task_id,
                            "attempt": event.attempt,
                        },
                    )
                )

            report = MultiAgentCoordinator(
                self.workspace,
                executor,
                config=MultiAgentConfig(),
                on_event=on_task_event,
                store=store,
                plan_id=plan.plan_id,
            )
            self._team_coordinator = report
            result = report.run(task, tasks)
            self.last_team = result
            self._state = "team_passed" if result.accepted else "team_failed"
            return result
        except Exception:
            self._state = "team_error"
            if store is not None and plan is not None:
                with suppress(Exception):
                    store.update_plan_status(plan.plan_id, "failed")
            raise
        finally:
            self._team_coordinator = None
            self._busy = False

    def team_summary(self) -> str:
        snapshot = self.resources.snapshot()
        resource_line = (
            f"resources: running={snapshot.running} read={snapshot.read_running} "
            f"write={snapshot.write_running} waiting={snapshot.waiting}"
        )
        if self.last_team is not None:
            lines = [
                f"team: {self.last_team.summary} accepted={self.last_team.accepted}",
                resource_line,
            ]
            for task in self.last_team.tasks:
                lines.append(
                    f"{task.task_id} [{task.assigned_agent.value}] {task.status.value}"
                    + (f" error={task.error}" if task.error else "")
                )
            if self.last_team.unverified:
                lines.append("未验证: " + "; ".join(self.last_team.unverified))
            return "\n".join(lines)
        try:
            store = self._get_team_store()
            plans = store.list_plans(limit=5)
        except Exception as exc:  # noqa: BLE001
            return f"没有可读取的多 Agent 任务记录: {type(exc).__name__}: {exc}"
        if not plans:
            return "没有多 Agent 任务记录。"
        lines = [resource_line]
        for plan in plans:
            lines.append(
                f"{plan.plan_id} [{plan.status}] {plan.user_request[:80]} "
                f"workspace={plan.workspace}"
            )
            for task in store.list_tasks(plan.plan_id):
                lines.append(
                    f"  {task.task_id} [{task.assigned_agent.value}] {task.status.value}"
                    + (f" error={task.error}" if task.error else "")
                )
        return "\n".join(lines)

    def cancel(self) -> bool:
        if self._team_coordinator is not None:
            cancelled = self._team_coordinator.cancel()
            if cancelled:
                self._state = "cancelling"
                return True
        turn_id = self.events.turn_id
        if not turn_id:
            return False
        try:
            self.lifecycle.request_cancel(turn_id, reason="tui_user")
        except DcaError:
            return False
        self._state = "cancelling"
        return True

    def review_last(self) -> ReviewResult | None:
        if self.last_report is None:
            return None
        if self.last_report.changes is None or self.last_report.plan is None:
            return None
        self.last_review = DiffReviewer().review(self.last_report.changes, self.last_report.plan)
        return self.last_review

    def diff_text(self) -> str:
        if not self.events.last_diffs:
            return "No Diff recorded in this TUI session."
        chunks = []
        for item in self.events.last_diffs:
            chunks.append(f"--- {item['path']} ---\n{item['diff']}")
        return "\n\n".join(chunks)

    def status_text(self) -> str:
        snapshot = self.snapshot()
        lines = [
            f"workspace: {snapshot.workspace}",
            f"session: {snapshot.session_id}",
            f"turn: {self.turn_id}",
            f"model: {snapshot.model}",
            f"state: {snapshot.state}",
            f"permission: {snapshot.permission}",
        ]
        lines.append("allowed_files: " + (", ".join(self.allowed_files) or "(none)"))
        if self.last_report is not None:
            lines.append(f"last_report: {self.last_report.status.value}")
            lines.append(f"last_passed: {str(self.last_report.passed).lower()}")
        return "\n".join(lines)


__all__ = ["TuiController", "TuiSnapshot"]
