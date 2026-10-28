from __future__ import annotations

import importlib.metadata
from pathlib import Path

from langchain_core.messages import AIMessage
from tests.support import AllowAll, ScriptedModel

from dca.agent import AgentAdapter
from dca.events import EventBus
from dca.services.execution import CancelToken, ExecutionService
from dca.services.permission import PermissionService
from dca.services.policy import Policy
from dca.services.workspace import WorkspaceService
from dca.tools import ToolContext, build_tools


def test_pinned_deepagents_version() -> None:
    assert importlib.metadata.version("deepagents") == "0.7.32"


def _adapter(workspace: Path) -> AgentAdapter:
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
    model = ScriptedModel(responses=[AIMessage(content="done")])
    return AgentAdapter(model, build_tools(context))


def test_tool_node_contains_only_dca_implementations(workspace: Path) -> None:
    adapter = _adapter(workspace)
    graph = adapter._graph  # framework contract check for the pinned version
    tools_by_name = graph.nodes["tools"].bound.tools_by_name
    assert set(tools_by_name) == {
        "read_file",
        "search",
        "codebase",
        "edit_file",
        "run_command",
        "run_tests",
    }
    for tool in tools_by_name.values():
        module = getattr(getattr(tool, "func", None), "__module__", "")
        assert not module.startswith("deepagents."), f"built-in tool leaked: {tool.name}"
    assert adapter.tool_names == set(tools_by_name)


def test_graph_invocation_returns_final_message(workspace: Path) -> None:
    adapter = _adapter(workspace)
    result = adapter.run("hi", session_id="s", cancel_token=CancelToken())
    assert result.final_message == "done"
