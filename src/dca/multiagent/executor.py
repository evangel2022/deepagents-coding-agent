"""Real subagent execution through the existing Session/AgentAdapter kernel."""

from __future__ import annotations

import threading
import time
from dataclasses import replace

from langchain_core.language_models import BaseChatModel

from dca.cancel import CancelToken
from dca.multiagent.models import (
    ROLE_TOOLS,
    AgentRole,
    SubTask,
    SubTaskResult,
    SubTaskStatus,
)
from dca.multiagent.registry import AgentProfile, AgentRegistry, default_registry
from dca.multiagent.resources import (
    ResourceCancelled,
    ResourceManager,
    ResourceTimeout,
)
from dca.multiagent.worktree import WorktreeManager, WorktreeProfile
from dca.services.permission import ApprovalHandler
from dca.services.workspace import WorkspaceService
from dca.session import SessionConfig, SessionService, SessionStatus, TaskSessionManager
from dca.workflow.changeset import ChangeSetManager


class SessionSubTaskExecutor:
    """Execute one subtask as a real Session with role-restricted tools.

    Research/review/test tasks are read-only.  Coding tasks use a
    ``ChangeSetManager`` write scope; when a WorktreeManager is supplied, each
    coding task runs inside its own registered Git worktree.
    """

    def __init__(
        self,
        workspace: WorkspaceService,
        model: str | BaseChatModel,
        *,
        base_config: SessionConfig | None = None,
        approval_handler: ApprovalHandler | None = None,
        model_label: str | None = None,
        registry: AgentRegistry | None = None,
        resources: ResourceManager | None = None,
        worktree_manager: WorktreeManager | None = None,
    ) -> None:
        self.workspace = workspace
        self.model = model
        self.base_config = base_config
        self.approval_handler = approval_handler
        self.model_label = model_label
        self.registry = registry or default_registry()
        self.resources = resources or ResourceManager()
        self.worktree_manager = worktree_manager

    def __call__(self, task: SubTask, cancel: threading.Event) -> SubTaskResult:
        started = time.monotonic()
        token = CancelToken()
        stop_watch = threading.Event()

        def watch_cancel() -> None:
            while not stop_watch.wait(0.02):
                if cancel.is_set():
                    token.cancel("subtask_cancelled")
                    return

        watcher = threading.Thread(target=watch_cancel, daemon=True)
        watcher.start()
        try:
            try:
                profile = self.registry.resolve_for_task(
                    task.assigned_agent,
                    required_capabilities=(task.task_type,) if task.task_type else (),
                )
            except Exception as exc:  # noqa: BLE001
                return self._failed(task, "agent_unavailable", str(exc), started)
            execution_workspace = self.workspace
            worktree: WorktreeProfile | None = None
            if (
                self.worktree_manager is not None
                and task.assigned_agent is AgentRole.CODING
                and task.is_write
            ):
                try:
                    worktree = self.worktree_manager.create_worktree(
                        task.plan_id,
                        task.task_id,
                        profile.agent_id,
                    )
                    execution_workspace = WorkspaceService(worktree.workspace_path)
                except Exception as exc:  # noqa: BLE001
                    return self._failed(task, "worktree_unavailable", str(exc), started)
            try:
                with self.resources.acquire(
                    str(execution_workspace.root),
                    write=task.is_write,
                    timeout_s=task.timeout_s,
                    cancel_token=token,
                    agent_id=profile.agent_id,
                    max_agent_concurrency=profile.max_concurrency,
                    task_id=task.task_id,
                    plan_id=task.plan_id,
                ):
                    result = self._run(task, token, started, profile, execution_workspace)
            except ResourceCancelled:
                self._mark_failed(worktree, "resource_cancelled")
                return self._failed(task, "resource_cancelled", "资源等待已取消", started)
            except ResourceTimeout:
                self._mark_failed(worktree, "resource_timeout")
                return self._failed(task, "resource_timeout", "等待资源超时", started)
            if worktree is not None:
                assert self.worktree_manager is not None
                if result.status is SubTaskStatus.SUCCEEDED:
                    try:
                        self.worktree_manager.mark_worktree_completed(task.task_id)
                    except Exception as exc:  # noqa: BLE001
                        return self._failed(task, "worktree_state_error", str(exc), started)
                else:
                    self._mark_failed(worktree, result.error or result.status.value)
            return result
        finally:
            stop_watch.set()

    def _mark_failed(self, worktree: WorktreeProfile | None, error: str) -> None:
        if worktree is None or self.worktree_manager is None:
            return
        try:
            self.worktree_manager.mark_worktree_failed(worktree.task_id, error)
        except Exception:  # noqa: BLE001
            return

    def _run(
        self,
        task: SubTask,
        token: CancelToken,
        started: float,
        profile: AgentProfile,
        workspace: WorkspaceService,
    ) -> SubTaskResult:
        if task.assigned_agent is AgentRole.CODING:
            allowed = tuple(task.write_paths)
            try:
                scope = ChangeSetManager(workspace, allowed)
            except Exception as exc:  # noqa: BLE001
                return self._failed(task, "write_scope_error", str(exc), started)
            if scope.dirty_allowed:
                return self._failed(
                    task,
                    "dirty_target",
                    "目标已有未提交修改: " + ", ".join(scope.dirty_allowed),
                    started,
                )
        else:
            scope = None

        read_only = profile.read_only
        base = self.base_config or SessionConfig(
            task=task.objective,
            workspace_root=workspace.root,
            model=self.model,
            model_label=self.model_label,
        )
        config = replace(
            base,
            task=task.objective,
            workspace_root=workspace.root,
            model=self.model,
            model_label=self.model_label or base.model_label,
            read_only=read_only,
            interactive=self.approval_handler is not None,
            approval_handler=self.approval_handler,
            session_timeout_s=min(base.session_timeout_s, task.timeout_s, profile.timeout_s),
            write_scope=scope,
            allowed_tools=profile.allowed_tools,
            lifecycle=SessionService(workspace.root),
            request_id=task.task_id,
            cancel_token=token,
        )
        try:
            result = TaskSessionManager().run(config)
        except Exception as exc:  # noqa: BLE001
            return self._failed(task, type(exc).__name__, str(exc), started)
        elapsed = time.monotonic() - started
        changes = tuple(change.path for change in result.changes)
        tests_run = tuple(test.command_id for test in result.tests)
        tests_passed = sum(
            int((test.summary or {}).get("passed", 0)) for test in result.tests if test.summary
        )
        tests_failed = sum(
            int((test.summary or {}).get("failed", 0)) for test in result.tests if test.summary
        )
        error = result.error or {}
        error_type = str(error.get("type") or error.get("error_type") or "")
        illegal_tools = set(result.tool_calls) - ROLE_TOOLS[task.assigned_agent]
        if illegal_tools:
            status = SubTaskStatus.FAILED
            error_type = "tool_not_permitted"
        elif result.status is SessionStatus.COMPLETED:
            if result.denials:
                status = SubTaskStatus.FAILED
                error_type = "tool_denied"
            elif task.assigned_agent is AgentRole.CODING and not changes:
                status = SubTaskStatus.FAILED
                error_type = "no_changes"
            else:
                status = SubTaskStatus.SUCCEEDED
        elif result.status is SessionStatus.CANCELLED:
            status = SubTaskStatus.CANCELLED
        else:
            status = SubTaskStatus.FAILED
        return SubTaskResult(
            task_id=task.task_id,
            status=status,
            summary=result.final_message[:2000],
            files_changed=changes,
            evidence=tuple(
                item
                for item in (
                    f"session={result.session_id}",
                    f"status={result.status.value}",
                    f"model={result.model_label}",
                )
            ),
            tests_run=tests_run,
            tests_passed=tests_passed,
            tests_failed=tests_failed,
            unresolved_issues=((str(error.get("message")),) if error else ()),
            actual_usage={
                "available": False,
                "calls": 1,
                "model": result.model_label,
                "note": "提供商未返回可验证 token 用量",
            },
            elapsed_s=elapsed,
            retryable=error_type
            in {"timeout", "connection_failed", "server_error", "rate_limited"},
            error_type=error_type,
            error=str(error.get("message", "")) if error else "",
        )

    @staticmethod
    def _failed(task: SubTask, error_type: str, message: str, started: float) -> SubTaskResult:
        return SubTaskResult(
            task_id=task.task_id,
            status=SubTaskStatus.FAILED,
            summary=message,
            elapsed_s=time.monotonic() - started,
            error_type=error_type,
            error=message,
            retryable=False,
        )


__all__ = ["SessionSubTaskExecutor"]
