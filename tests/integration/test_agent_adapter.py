from __future__ import annotations

from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from tests.support import AllowAll, ScriptedModel

from dca.agent import AgentAdapter
from dca.errors import AgentError, BudgetExhausted, CancelledError
from dca.events import EventBus
from dca.services.execution import CancelToken, ExecutionService
from dca.services.permission import PermissionService
from dca.services.policy import Policy
from dca.services.workspace import WorkspaceService
from dca.tools import ToolContext, build_tools


def _tools(workspace: Path):
    ws = WorkspaceService(workspace)
    bus = EventBus("test")
    permission = PermissionService(Policy(), bus, approval=AllowAll(), interactive=True)
    execution = ExecutionService(workspace)
    context = ToolContext(
        workspace=ws,
        permission=permission,
        execution=execution,
        events=bus,
        session_id="test",
        cancel_token=CancelToken(),
    )
    return build_tools(context), bus


def test_adapter_model_sees_exactly_the_six_dca_tools(workspace: Path) -> None:
    tools, _bus = _tools(workspace)
    model = ScriptedModel(responses=[AIMessage(content="done")])
    adapter = AgentAdapter(model, tools)
    adapter.run("hi", session_id="s", cancel_token=CancelToken())
    assert adapter.tool_names == {
        "read_file",
        "search",
        "codebase",
        "edit_file",
        "run_command",
        "run_tests",
    }
    assert model.seen_tools
    assert set(model.seen_tools[-1]) == adapter.tool_names
    assert "write_file" not in model.seen_tools[-1]


def test_builtin_write_file_is_not_dispatchable(workspace: Path, outside: Path) -> None:
    tools, _bus = _tools(workspace)
    target = outside / "bypass.txt"
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"file_path": str(target), "content": "bypass"},
                        "id": "c1",
                    }
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    adapter = AgentAdapter(model, tools)
    result = adapter.run("hi", session_id="s", cancel_token=CancelToken())
    assert result.tool_errors
    assert "not available" in result.tool_errors[0] or "not a valid tool" in result.tool_errors[0]
    assert not target.exists()


def test_own_read_file_respects_workspace_boundary(workspace: Path, outside: Path) -> None:
    tools, bus = _tools(workspace)
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "read_file",
                        "args": {"path": "../outside/secret.txt"},
                        "id": "c1",
                    }
                ],
            ),
            AIMessage(content="denied"),
        ]
    )
    adapter = AgentAdapter(model, tools)
    result = adapter.run("hi", session_id="s", cancel_token=CancelToken())
    assert result.final_message == "denied"
    assert any(event.type == "tool.denied" for event in bus.events)
    assert not any("outside secret" in str(event.payload) for event in bus.events)


def test_model_failure_raises_agent_error(workspace: Path) -> None:
    tools, _bus = _tools(workspace)
    model = ScriptedModel(responses=[])
    adapter = AgentAdapter(model, tools)
    with pytest.raises(AgentError):
        adapter.run("hi", session_id="s", cancel_token=CancelToken())


def test_budget_exhaustion(workspace: Path) -> None:
    tools, _bus = _tools(workspace)
    responses = [
        AIMessage(
            content="",
            tool_calls=[{"name": "read_file", "args": {"path": "hello.txt"}, "id": f"c{i}"}],
        )
        for i in range(20)
    ]
    model = ScriptedModel(responses=responses)
    adapter = AgentAdapter(model, tools)
    with pytest.raises(BudgetExhausted):
        adapter.run("loop", session_id="s", cancel_token=CancelToken(), max_steps=1)


def test_cancel_before_run(workspace: Path) -> None:
    tools, _bus = _tools(workspace)
    model = ScriptedModel(responses=[AIMessage(content="done")])
    adapter = AgentAdapter(model, tools)
    token = CancelToken()
    token.cancel("user")
    with pytest.raises(CancelledError):
        adapter.run("hi", session_id="s", cancel_token=token)


def test_missing_file_is_a_tool_error(workspace: Path) -> None:
    tools, bus = _tools(workspace)
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "missing.txt"}, "id": "c1"}],
            ),
            AIMessage(content="missing"),
        ]
    )
    adapter = AgentAdapter(model, tools)
    adapter.run("hi", session_id="s", cancel_token=CancelToken())
    assert any(event.type == "tool.failed" for event in bus.events)
