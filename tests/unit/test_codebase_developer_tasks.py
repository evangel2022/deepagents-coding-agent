from __future__ import annotations

import inspect
from pathlib import Path

from langchain_core.messages import AIMessage
from langgraph.prebuilt.tool_node import ToolNode
from tests.support import ScriptedModel

from dca.agent import AgentAdapter
from dca.events import EventBus
from dca.services.execution import CancelToken, ExecutionService
from dca.services.permission import PermissionService
from dca.services.policy import Policy
from dca.services.workspace import WorkspaceService
from dca.tools import ToolContext, build_tools
from dca.tools.codebase import CodebaseService

ROOT = Path(__file__).resolve().parents[2]


def _service() -> CodebaseService:
    return CodebaseService(WorkspaceService(ROOT))


def test_task_a_locates_cli_to_agent_creation_chain() -> None:
    service = _service()
    entry = service.search_code("dca.cli.main:main", max_results=5)
    assert any(hit.path == "pyproject.toml" for hit in entry.hits)
    main_hit = next(
        hit
        for hit in service.search_code("def main", max_results=20).hits
        if hit.path == "src/dca/cli/main.py"
    )
    main = service.read_slice(
        "src/dca/cli/main.py",
        start_line=max(1, main_hit.line - 5),
        end_line=main_hit.line + 45,
    )
    assert "def main" in main["content"]
    assert "_cmd_run" in main["content"]
    manager = service.search_code("TaskSessionManager", max_results=20)
    assert any(hit.path == "src/dca/session/manager.py" for hit in manager.hits)
    adapter = service.search_code("create_deep_agent", max_results=20)
    assert any(hit.path == "src/dca/agent/adapter.py" for hit in adapter.hits)
    source = service.read_slice("src/dca/session/manager.py", start_line=420, end_line=435)
    assert "build_tools" in source["content"]
    assert "AgentAdapter" in source["content"]


def test_task_b_distinguishes_direct_call_from_toolnode_dispatch() -> None:
    ws = WorkspaceService(ROOT)
    bus = EventBus("task-b")
    context = ToolContext(
        workspace=ws,
        permission=PermissionService(Policy(), bus, interactive=False),
        execution=ExecutionService(ROOT),
        events=bus,
        session_id="test",
        cancel_token=CancelToken(),
    )
    tools = build_tools(context)
    names = {tool.name for tool in tools}
    assert {"read_file", "search", "codebase", "edit_file", "run_command", "run_tests"} <= names

    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "codebase",
                        "args": {"op": "map", "max_results": 3},
                        "id": "map-1",
                    }
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    adapter = AgentAdapter(model, tools)
    bound = adapter._graph.nodes["tools"].bound
    assert isinstance(bound, ToolNode)
    assert inspect.iscoroutinefunction(bound._func) is False
    result = adapter.run("inspect", session_id="s", cancel_token=CancelToken())
    assert result.final_message == "done"
    assert result.tool_calls == ("codebase",)

    registry = ws.read_text(ws.resolve("src/dca/tools/registry.py"), limit=2000, max_bytes=100_000)
    assert "def build_tools" in registry.content
    assert "return [read_file, search, codebase_tool, edit_file, run_command, run_tests]" in (
        registry.content
    )


def test_task_c_context_includes_implementation_callers_types_and_tests() -> None:
    context = _service().context(
        "给 CodebaseService.context 增加参数校验，需要先检查哪些文件和测试？",
        query="CodebaseService.context",
        budget_chars=9000,
        max_files=12,
    )
    paths = {item["path"] for item in context["files"]}
    assert "src/dca/tools/codebase/service.py" in paths
    assert "src/dca/tools/codebase/context.py" in paths
    assert "src/dca/tools/registry.py" in paths
    assert "src/dca/tools/codebase/models.py" in paths
    assert "tests/unit/test_context_builder.py" in paths
    assert context["budget"]["used_chars"] <= context["budget"]["limit_chars"]
    assert any(
        item["source"].startswith("src/dca/tools/codebase/service.py:")
        for item in context["snippets"]
    )
