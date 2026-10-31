from __future__ import annotations

import threading
import time
from contextlib import suppress
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from tests.support import AllowAll, ScriptedModel

from dca.cancel import CancelToken
from dca.multiagent.executor import SessionSubTaskExecutor
from dca.multiagent.models import ROLE_TOOLS, AgentRole, SubTask, SubTaskResult, SubTaskStatus
from dca.multiagent.registry import (
    AgentCapabilityError,
    AgentDisabled,
    AgentNotFound,
    AgentProfile,
    AgentRegistry,
    AgentRegistryError,
    DuplicateAgent,
)
from dca.multiagent.resources import (
    ResourceCancelled,
    ResourceManager,
    ResourceTimeout,
)
from dca.services.workspace import WorkspaceService


def _profile(
    agent_id: str = "coding",
    role: AgentRole = AgentRole.CODING,
    *,
    enabled: bool = True,
    capabilities: frozenset[str] | None = None,
) -> AgentProfile:
    return AgentProfile(
        agent_id=agent_id,
        role=role,
        description=agent_id,
        capabilities=capabilities or frozenset({role.value}),
        allowed_tools=ROLE_TOOLS[role],
        read_only=role is not AgentRole.CODING,
        enabled=enabled,
    )


def _task(
    task_id: str = "task-1",
    *,
    role: AgentRole = AgentRole.CODING,
    write: tuple[str, ...] = ("x.py",),
    timeout_s: float = 5,
) -> SubTask:
    return SubTask(
        task_id=task_id,
        title=task_id,
        objective=task_id,
        task_type=role.value,
        assigned_agent=role,
        write_paths=write,
        timeout_s=timeout_s,
    )


def test_registry_register_query_duplicate_and_missing() -> None:
    registry = AgentRegistry()
    assert registry.get("coding").role is AgentRole.CODING
    assert registry.for_role(AgentRole.RESEARCH).agent_id == "research"
    assert {profile.agent_id for profile in registry.available()} == {
        "research",
        "coding",
        "test",
        "review",
    }
    with pytest.raises(DuplicateAgent):
        registry.register(_profile())
    with pytest.raises(AgentNotFound):
        registry.get("missing")
    with pytest.raises(AgentNotFound):
        AgentRegistry([_profile()]).for_role(AgentRole.REVIEW)


def test_registry_disabled_and_capability_mismatch() -> None:
    disabled = AgentRegistry([_profile(enabled=False)])
    with pytest.raises(AgentDisabled):
        disabled.for_role(AgentRole.CODING)
    registry = AgentRegistry([_profile(capabilities=frozenset({"coding"}))])
    with pytest.raises(AgentCapabilityError):
        registry.resolve_for_task(AgentRole.CODING, required_capabilities=("special",))
    assert (
        registry.resolve_for_task(AgentRole.CODING, required_capabilities=("coding",)).agent_id
        == "coding"
    )


def test_registry_role_tools_and_read_only_profiles() -> None:
    registry = AgentRegistry()
    assert registry.get("research").read_only
    assert "edit_file" not in registry.get("research").allowed_tools
    assert registry.get("test").read_only
    assert "edit_file" not in registry.get("test").allowed_tools
    assert registry.get("review").read_only
    assert "edit_file" not in registry.get("review").allowed_tools
    assert not registry.get("coding").read_only
    assert registry.get("coding").allowed_tools <= ROLE_TOOLS[AgentRole.CODING]
    with pytest.raises(AgentRegistryError):
        AgentProfile(
            agent_id="bad",
            role=AgentRole.RESEARCH,
            description="bad",
            capabilities=frozenset({"research"}),
            allowed_tools=frozenset({"edit_file"}),
            read_only=True,
        ).validate()


def test_resource_global_read_write_limits_and_stats() -> None:
    manager = ResourceManager(max_concurrency=2, max_read_concurrency=2, max_write_concurrency=1)
    read_leases = [manager.acquire("a", write=False), manager.acquire("b", write=False)]
    assert manager.snapshot().read_running == 2
    third: list[object] = []

    def acquire_third() -> None:
        with suppress(ResourceTimeout):
            third.append(manager.acquire("c", write=False, timeout_s=0.1))

    thread = threading.Thread(target=acquire_third)
    thread.start()
    thread.join()
    assert third == []
    for lease in read_leases:
        lease.release()
    lease = manager.acquire("a", write=True)
    assert manager.snapshot().write_running == 1
    assert manager.snapshot().locked_workspaces == ("a",)
    lease.release()
    assert manager.snapshot().running == 0


def test_resource_workspace_write_mutex_and_different_workspaces() -> None:
    manager = ResourceManager(max_concurrency=2, max_write_concurrency=2)
    first = manager.acquire("same", write=True)
    results: list[object] = []

    def second_write() -> None:
        with suppress(ResourceTimeout):
            results.append(manager.acquire("same", write=True, timeout_s=0.1))

    thread = threading.Thread(target=second_write)
    thread.start()
    thread.join()
    assert results == []
    other = manager.acquire("other", write=True, timeout_s=0.2)
    assert manager.snapshot().write_running == 2
    first.release()
    other.release()


def test_resource_read_not_blocked_by_workspace_write() -> None:
    manager = ResourceManager(max_concurrency=2, max_read_concurrency=1)
    write = manager.acquire("same", write=True)
    read = manager.acquire("same", write=False)
    assert manager.snapshot().read_running == 1
    read.release()
    write.release()


def test_resource_exception_timeout_cancel_and_idempotent_release() -> None:
    manager = ResourceManager(max_concurrency=1, max_read_concurrency=1)
    with pytest.raises(RuntimeError), manager.acquire("w", write=True):
        raise RuntimeError("boom")
    assert manager.snapshot().running == 0

    lease = manager.acquire("w", write=True)
    with pytest.raises(ResourceTimeout):
        manager.acquire("w", write=True, timeout_s=0.05)
    token = CancelToken()
    errors: list[BaseException] = []

    def wait_cancel() -> None:
        try:
            manager.acquire("w", write=True, cancel_token=token)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=wait_cancel)
    thread.start()
    time.sleep(0.05)
    token.cancel()
    thread.join(timeout=1)
    assert errors and isinstance(errors[0], ResourceCancelled)
    lease.release()
    lease.release()
    assert manager.snapshot().running == 0


def test_resource_per_agent_limit() -> None:
    manager = ResourceManager(max_concurrency=2, max_read_concurrency=2)
    first = manager.acquire("a", write=False, agent_id="research", max_agent_concurrency=1)
    with pytest.raises(ResourceTimeout):
        manager.acquire(
            "a",
            write=False,
            agent_id="research",
            max_agent_concurrency=1,
            timeout_s=0.05,
        )
    other = manager.acquire(
        "a", write=False, agent_id="review", max_agent_concurrency=1, timeout_s=0.1
    )
    first.release()
    other.release()


def test_resource_events_have_task_agent_and_lifecycle() -> None:
    events = []
    manager = ResourceManager(max_concurrency=1, max_read_concurrency=1, on_event=events.append)
    with manager.acquire(
        "ws",
        write=True,
        task_id="task-1",
        plan_id="plan-1",
        agent_id="coding",
        max_agent_concurrency=1,
    ):
        pass
    assert [event.event_type for event in events] == [
        "resource_waiting",
        "resource_acquired",
        "resource_released",
    ]
    assert all(event.task_id == "task-1" for event in events)
    assert all(event.plan_id == "plan-1" for event in events)
    assert all(event.agent_id == "coding" for event in events)


def test_resource_concurrent_stress_stays_bounded() -> None:
    manager = ResourceManager(max_concurrency=2, max_read_concurrency=2, max_write_concurrency=1)
    peak = 0
    lock = threading.Lock()

    def worker(index: int) -> None:
        nonlocal peak
        write = index % 3 == 0
        with manager.acquire(f"ws-{index}", write=write, timeout_s=2):
            with lock:
                current = manager.snapshot().running
                peak = max(peak, current)
            time.sleep(0.01)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert peak <= 2
    assert manager.snapshot().running == 0


def test_scheduler_workers_wait_for_resource_without_deadlock(tmp_path: Path) -> None:
    from dca.multiagent.models import MultiAgentConfig
    from dca.multiagent.scheduler import TaskScheduler

    manager = ResourceManager(max_concurrency=1, max_read_concurrency=1)
    tasks = [
        _task("r1", role=AgentRole.RESEARCH, write=(), timeout_s=2),
        _task("r2", role=AgentRole.RESEARCH, write=(), timeout_s=2),
    ]
    active = 0
    peak = 0
    lock = threading.Lock()

    def execute(task: SubTask, cancel: threading.Event) -> SubTaskResult:
        nonlocal active, peak
        del cancel
        with manager.acquire("ws", write=False, task_id=task.task_id, plan_id="p", timeout_s=2):
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1
        return SubTaskResult(task.task_id, SubTaskStatus.SUCCEEDED, "ok")

    run = TaskScheduler(tasks, execute, config=MultiAgentConfig(max_concurrency=2)).run()
    assert all(task.status is SubTaskStatus.SUCCEEDED for task in run.tasks)
    assert peak == 1
    assert manager.snapshot().running == 0


def test_executor_registry_and_resource_integration(tmp_path: Path) -> None:
    workspace = WorkspaceService(tmp_path)
    (tmp_path / "x.py").write_text("old\n", encoding="utf-8")
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {"path": "x.py", "mode": "overwrite", "new_string": "new\n"},
                        "id": "c1",
                    }
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    resources = ResourceManager(max_concurrency=1, max_read_concurrency=1, max_write_concurrency=1)
    executor = SessionSubTaskExecutor(
        workspace, model, approval_handler=AllowAll(), resources=resources
    )
    result = executor(_task(), threading.Event())
    assert result.status is SubTaskStatus.SUCCEEDED
    assert resources.snapshot().running == 0
    assert (tmp_path / "x.py").read_text(encoding="utf-8") == "new\n"


def test_executor_review_and_test_roles_are_read_only(tmp_path: Path) -> None:
    workspace = WorkspaceService(tmp_path)
    (tmp_path / "x.py").write_text("original\n", encoding="utf-8")
    for role in (AgentRole.TEST, AgentRole.REVIEW):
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
                                "new_string": "hacked\n",
                            },
                            "id": f"{role.value}-1",
                        }
                    ],
                ),
                AIMessage(content="done"),
            ]
        )
        executor = SessionSubTaskExecutor(workspace, model, approval_handler=AllowAll())
        result = executor(
            _task(
                task_id=f"{role.value}-1",
                role=role,
                write=(),
            ),
            threading.Event(),
        )
        assert result.status is not SubTaskStatus.SUCCEEDED
        assert (tmp_path / "x.py").read_text(encoding="utf-8") == "original\n"


def test_executor_task_timeout_releases_resources(tmp_path: Path) -> None:
    workspace = WorkspaceService(tmp_path)
    model = ScriptedModel(responses=[AIMessage(content="late")], delay_s=0.2)
    resources = ResourceManager(max_concurrency=1, max_read_concurrency=1)
    executor = SessionSubTaskExecutor(
        workspace, model, approval_handler=AllowAll(), resources=resources
    )
    result = executor(_task(timeout_s=0.05), threading.Event())
    assert result.status is not SubTaskStatus.SUCCEEDED
    assert resources.snapshot().running == 0


def test_executor_disabled_agent_and_resource_timeout_do_not_start_agent(
    tmp_path: Path,
) -> None:
    workspace = WorkspaceService(tmp_path)
    (tmp_path / "x.py").write_text("original\n", encoding="utf-8")
    model = ScriptedModel(responses=[AIMessage(content="should not run")])
    registry = AgentRegistry([_profile(enabled=False)])
    executor = SessionSubTaskExecutor(
        workspace, model, approval_handler=AllowAll(), registry=registry
    )
    result = executor(_task(), threading.Event())
    assert result.status is SubTaskStatus.FAILED
    assert result.error_type == "agent_unavailable"
    assert model.index == 0

    resources = ResourceManager(max_concurrency=1, max_read_concurrency=1)
    held = resources.acquire("workspace", write=True)
    executor = SessionSubTaskExecutor(
        workspace, model, approval_handler=AllowAll(), resources=resources
    )
    task = _task(timeout_s=0.05)
    task.workspace_id = "workspace"
    result = executor(task, threading.Event())
    held.release()
    assert result.status is SubTaskStatus.FAILED
    assert result.error_type == "resource_timeout"
    assert model.index == 0
