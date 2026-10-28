from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from tests.support import AllowAll, DenyAll, ScriptedModel

from dca.agent import AgentAdapter
from dca.errors import AgentError, CheckpointMissingError, DuplicateRequest
from dca.events import EventBus
from dca.persistence import (
    ApprovalStatus,
    CheckpointStore,
    TurnStatus,
)
from dca.services.execution import CancelToken, ExecutionService
from dca.services.permission import PermissionService
from dca.services.policy import Policy
from dca.services.workspace import WorkspaceService
from dca.session import SessionConfig, SessionService, SessionStatus, TaskSessionManager
from dca.tools import ToolContext, build_tools


def test_persistent_run_records_turn_checkpoint_and_events(workspace: Path) -> None:
    service = SessionService(workspace)
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "hello.txt"}, "id": "c1"}],
            ),
            AIMessage(content="done"),
        ]
    )
    result = TaskSessionManager().run(
        SessionConfig(
            task="read hello",
            workspace_root=workspace,
            model=model,
            lifecycle=service,
            request_id="persist-1",
            approval_handler=AllowAll(),
            interactive=True,
            session_timeout_s=60,
        )
    )
    assert result.status is SessionStatus.COMPLETED
    assert result.turn_id
    assert result.checkpoint_id
    turn = service.get_turn(result.turn_id)
    assert turn.status is TurnStatus.COMPLETED
    assert turn.checkpoint_path and Path(turn.checkpoint_path).exists()
    store = CheckpointStore(Path(turn.checkpoint_path), require_existing=True)
    try:
        ref = store.validate(result.turn_id, expected_version=turn.checkpoint_version)
        assert ref.checkpoint_id
    finally:
        store.close()
    events = [
        __import__("json").loads(line)
        for line in result.audit_path.read_text(encoding="utf-8").splitlines()
        if line
    ]
    types = [event["type"] for event in events]
    assert "turn.created" in types
    assert "turn.started" in types
    assert "turn.completed" in types
    assert "tool.completed" in types
    assert "tool.finished" not in types
    assert all(event["event_id"] for event in events)
    assert len({event["event_id"] for event in events}) == len(events)
    assert all(event["turn_id"] == result.turn_id for event in events)
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))


def test_duplicate_request_is_idempotent(workspace: Path) -> None:
    service = SessionService(workspace)
    model = ScriptedModel(
        responses=[
            AIMessage(content="done"),
            AIMessage(content="done again"),
        ]
    )
    kwargs = dict(
        task="same",
        workspace_root=workspace,
        model=model,
        lifecycle=service,
        request_id="same-request",
        approval_handler=AllowAll(),
        interactive=True,
        session_timeout_s=60,
    )
    first = TaskSessionManager().run(SessionConfig(**kwargs))
    with pytest.raises(DuplicateRequest):
        TaskSessionManager().run(SessionConfig(**kwargs))
    assert service.get_turn(first.turn_id).status is TurnStatus.COMPLETED


def test_agent_resume_does_not_repeat_completed_tool(tmp_path: Path) -> None:
    calls: list[str] = []

    @tool("probe")
    def probe(value: str) -> dict[str, object]:
        """Record a probe call."""
        calls.append(value)
        return {"ok": value}

    store = CheckpointStore(tmp_path / "checkpoints.sqlite")
    first_model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "probe", "args": {"value": "x"}, "id": "call-1"}],
            )
        ]
    )
    first = AgentAdapter(first_model, [probe], checkpointer=store.saver)
    with pytest.raises(AgentError):
        first.run(
            "probe",
            session_id="s",
            cancel_token=CancelToken(),
            thread_id="turn-resume",
        )
    assert calls == ["x"]

    second_model = ScriptedModel(responses=[AIMessage(content="done")])
    second = AgentAdapter(second_model, [probe], checkpointer=store.saver)
    result = second.run(
        "probe",
        session_id="s",
        cancel_token=CancelToken(),
        thread_id="turn-resume",
        resume=True,
    )
    assert result.final_message == "done"
    assert result.resumed is True
    assert calls == ["x"]
    store.close()


def test_manager_resumes_interrupted_turn_from_checkpoint(workspace: Path) -> None:
    service = SessionService(workspace)
    session = service.create_session(model_label="test:model", request_id="resume-s")
    turn = service.create_turn(session.session_id, task="read hello", request_id="resume-t")
    service.transition(turn.turn_id, TurnStatus.RUNNING)

    ws = WorkspaceService(workspace)
    bus = EventBus("test")
    permission = PermissionService(Policy(), bus, approval=AllowAll(), interactive=True)
    execution = ExecutionService(workspace)
    context = ToolContext(
        workspace=ws,
        permission=permission,
        execution=execution,
        events=bus,
        session_id=session.session_id,
        cancel_token=CancelToken(),
    )
    tools = build_tools(context)
    checkpoint_path = workspace / ".dca" / "sessions" / session.session_id / "checkpoints.sqlite"
    checkpoint_store = CheckpointStore(checkpoint_path)
    first_model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "hello.txt"}, "id": "read-1"}],
            )
        ]
    )
    first_adapter = AgentAdapter(first_model, tools, checkpointer=checkpoint_store.saver)
    with pytest.raises(AgentError):
        first_adapter.run(
            "read hello",
            session_id=session.session_id,
            cancel_token=CancelToken(),
            thread_id=turn.turn_id,
        )
    ref = checkpoint_store.validate(turn.turn_id)
    service.set_checkpoint(
        turn.turn_id,
        thread_id=turn.turn_id,
        checkpoint_id=ref.checkpoint_id,
        checkpoint_ns=ref.checkpoint_ns,
        path=checkpoint_path,
        version=ref.version,
    )
    service.transition(turn.turn_id, TurnStatus.INTERRUPTED)
    checkpoint_store.close()

    resumed = TaskSessionManager().run(
        SessionConfig(
            task="read hello",
            workspace_root=workspace,
            model=ScriptedModel(responses=[AIMessage(content="recovered")]),
            lifecycle=service,
            session_id=session.session_id,
            turn_id=turn.turn_id,
            resume=True,
            approval_handler=AllowAll(),
            interactive=True,
            session_timeout_s=60,
        )
    )
    assert resumed.status is SessionStatus.COMPLETED
    assert resumed.final_message == "recovered"
    assert service.get_turn(turn.turn_id).status is TurnStatus.COMPLETED


def test_approval_request_and_resolution_are_persisted(workspace: Path) -> None:
    service = SessionService(workspace)
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {
                            "path": "hello.txt",
                            "mode": "replace",
                            "old_string": "world",
                            "new_string": "DCA",
                        },
                        "id": "edit-1",
                    }
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    result = TaskSessionManager().run(
        SessionConfig(
            task="edit",
            workspace_root=workspace,
            model=model,
            lifecycle=service,
            request_id="approval-s",
            approval_handler=AllowAll(),
            interactive=True,
            session_timeout_s=60,
        )
    )
    assert result.status is SessionStatus.COMPLETED
    approvals = service.list_approvals(result.turn_id)
    assert len(approvals) == 1
    assert approvals[0].status is ApprovalStatus.ALLOWED
    assert approvals[0].args_hash
    assert approvals[0].args_summary["path"] == "hello.txt"
    assert approvals[0].expires_at is not None


def test_remote_cancel_request_reaches_managed_command(workspace: Path) -> None:
    service = SessionService(workspace)
    session = service.create_session(model_label="test:model", request_id="cancel-s")
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "run_command",
                        "args": {
                            "argv": [sys.executable, "-c", "import time; time.sleep(5)"],
                            "cwd": ".",
                        },
                        "id": "slow-1",
                    }
                ],
            ),
            AIMessage(content="finished"),
        ]
    )
    results = []

    def run_manager() -> None:
        results.append(
            TaskSessionManager().run(
                SessionConfig(
                    task="slow",
                    workspace_root=workspace,
                    model=model,
                    lifecycle=service,
                    request_id="cancel-s",
                    approval_handler=AllowAll(),
                    interactive=True,
                    session_timeout_s=60,
                )
            )
        )

    thread = threading.Thread(target=run_manager, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    turn_id = ""
    while time.monotonic() < deadline:
        turn = service.store.find_turn_by_request(session.session_id, "cancel-s")
        if turn is not None:
            turn_id = turn.turn_id
            break
        time.sleep(0.05)
    assert turn_id
    # Give the command a moment to start, then request cancellation from the
    # application-level store (the same path a separate CLI process will use).
    time.sleep(0.3)
    service.request_cancel(turn_id, "user")
    thread.join(timeout=10)
    assert results
    result = results[0]
    assert result.status is SessionStatus.CANCELLED
    assert service.get_turn(turn_id).status is TurnStatus.CANCELLED
    events = [
        __import__("json").loads(line)
        for line in result.audit_path.read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert any(event["type"] == "tool.exec.cancelled" for event in events)
    assert any(event["type"] == "turn.cancelled" for event in events)


def test_persistent_failure_marks_turn_failed(workspace: Path) -> None:
    service = SessionService(workspace)
    result = TaskSessionManager().run(
        SessionConfig(
            task="fail",
            workspace_root=workspace,
            model=ScriptedModel(responses=[]),
            lifecycle=service,
            request_id="fail-s",
            approval_handler=AllowAll(),
            interactive=True,
            session_timeout_s=60,
        )
    )
    assert result.status is SessionStatus.FAILED
    turn = service.get_turn(result.turn_id)
    assert turn.status is TurnStatus.FAILED
    assert turn.error_type == "agent_error"
    events = [
        __import__("json").loads(line)
        for line in result.audit_path.read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert any(event["type"] == "turn.failed" for event in events)


def test_denied_approval_is_persisted_and_not_executed(workspace: Path) -> None:
    service = SessionService(workspace)
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {
                            "path": "hello.txt",
                            "mode": "overwrite",
                            "new_string": "changed\n",
                        },
                        "id": "edit-deny",
                    }
                ],
            ),
            AIMessage(content="denied"),
        ]
    )
    result = TaskSessionManager().run(
        SessionConfig(
            task="edit",
            workspace_root=workspace,
            model=model,
            lifecycle=service,
            request_id="deny-s",
            approval_handler=DenyAll(),
            interactive=True,
            session_timeout_s=60,
        )
    )
    assert result.status is SessionStatus.COMPLETED
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hello\nworld\n"
    approval = service.list_approvals(result.turn_id)[0]
    assert approval.status is ApprovalStatus.DENIED
    assert approval.source == "user"


def test_resume_without_checkpoint_fails_closed(workspace: Path) -> None:
    service = SessionService(workspace)
    session = service.create_session(model_label="test:model", request_id="no-cp-s")
    turn = service.create_turn(session.session_id, task="missing cp", request_id="no-cp-t")
    service.transition(turn.turn_id, TurnStatus.RUNNING)
    service.transition(turn.turn_id, TurnStatus.INTERRUPTED)
    with pytest.raises(CheckpointMissingError):
        TaskSessionManager().run(
            SessionConfig(
                task="missing cp",
                workspace_root=workspace,
                model=ScriptedModel(responses=[AIMessage(content="should not run")]),
                lifecycle=service,
                session_id=session.session_id,
                turn_id=turn.turn_id,
                resume=True,
                approval_handler=AllowAll(),
                interactive=True,
                session_timeout_s=60,
            )
        )
    assert service.get_turn(turn.turn_id).status is TurnStatus.INTERRUPTED


def test_process_killed_during_approval_resumes_and_asks_again(workspace: Path) -> None:
    repo = Path(__file__).resolve().parents[2]
    marker = workspace / "approval.marker"
    child = repo / "tests" / "helpers" / "approval_crash_child.py"
    proc = subprocess.Popen(
        [sys.executable, str(child), str(workspace), str(marker)],
        cwd=repo,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not marker.exists():
        if proc.poll() is not None:
            stderr = proc.stderr.read() if proc.stderr is not None else ""
            raise AssertionError(f"approval child exited early: {stderr}")
        time.sleep(0.05)
    assert marker.exists(), "child never reached approval"
    proc.kill()
    proc.wait(timeout=10)

    service = SessionService(workspace)
    session = service.store.find_session_by_request("crash-approval")
    assert session is not None
    turn = service.store.find_turn_by_request(session.session_id, "crash-approval")
    assert turn is not None
    service.recover_session(session.session_id)
    interrupted = service.get_turn(turn.turn_id)
    assert interrupted.status is TurnStatus.INTERRUPTED
    old_approvals = service.list_approvals(turn.turn_id)
    assert len(old_approvals) == 1
    assert old_approvals[0].status is ApprovalStatus.EXPIRED
    assert old_approvals[0].source == "recovery"

    resumed = TaskSessionManager().run(
        SessionConfig(
            task="crash during approval",
            workspace_root=workspace,
            model=ScriptedModel(responses=[AIMessage(content="recovered after approval")]),
            lifecycle=service,
            session_id=session.session_id,
            turn_id=turn.turn_id,
            resume=True,
            approval_handler=AllowAll(),
            interactive=True,
            session_timeout_s=60,
        )
    )
    assert resumed.status is SessionStatus.COMPLETED
    assert resumed.final_message == "recovered after approval"
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hello\nafter-crash\n"
    approvals = service.list_approvals(turn.turn_id)
    assert [approval.status for approval in approvals] == [
        ApprovalStatus.EXPIRED,
        ApprovalStatus.ALLOWED,
    ]
    assert service.get_turn(turn.turn_id).status is TurnStatus.COMPLETED
