"""DeepAgents adapter.

The adapter owns graph construction and framework/event translation only.  It
never touches the filesystem or starts a process.  All side effects are in the
Tool Layer.

DeepAgents 0.7.32 keeps built-in filesystem tools dispatchable in the tool node
even when ``HarnessProfile.excluded_tools`` hides them from the model.  Hiding
is therefore not a security boundary.  This adapter additionally replaces the
``FilesystemMiddleware`` with one that exposes no built-in tools, and then
verifies the compiled tool node contains exactly our five tools.  If that
invariant fails, the agent refuses to build (fail closed).
"""

from __future__ import annotations

import traceback
from dataclasses import dataclass
from typing import Any

from deepagents import (
    GeneralPurposeSubagentProfile,
    HarnessProfile,
    create_deep_agent,
    register_harness_profile,
)
from deepagents.middleware.filesystem import FilesystemMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.errors import GraphRecursionError

from dca.cancel import CancelToken
from dca.errors import AgentError, BudgetExhausted, CancelledError, InternalError

_BUILTIN_TOOL_NAMES = frozenset({"ls", "write_file", "delete", "glob", "grep", "execute", "task"})
_SYSTEM_PROMPT = """You are a coding agent working inside one explicit workspace.

Rules:
- Use only the provided tools. Paths are workspace-relative or absolute inside
  the workspace; never try to escape it with .., ~, UNC, symlinks, or shell
  commands.
- Read a file before editing it, and pass the sha256 returned by read_file as
  expected_sha256 when possible.
- Use search to locate code before reading many files.
- edit_file edits are atomic and protected paths (.git, .dca, .env, *.pem,
  *.key, id_rsa*) are denied.
- run_command takes an explicit argv array, not a shell string. It needs human
  approval unless the exact argv prefix is allow-listed. The command is not OS
  sandboxed; an approved child process can access resources outside the
  workspace.
- run_tests uses only a test command configured by the user. Never invent test
  results. If a command is denied or fails, explain it and adapt.
- Finish with a concise summary: files changed, tests run, and anything that
  could not be completed.
"""


class _NoBuiltinFilesystemMiddleware(FilesystemMiddleware):
    """Replacement middleware with no built-in file tools.

    DeepAgents' ``FilesystemMiddleware`` requires ``read_file`` in its tools
    allow-list, but the compiled tool node still exposes every configured tool.
    Returning an empty tool list here removes all of them before Compile.
    """

    name = "FilesystemMiddleware"

    def _create_tools(self) -> list[BaseTool]:
        return []


@dataclass(frozen=True)
class AgentRunResult:
    final_message: str
    steps: int
    tool_calls: tuple[str, ...]
    model_label: str
    tool_errors: tuple[str, ...] = ()


class AgentAdapter:
    def __init__(
        self,
        model: str | BaseChatModel,
        tools: list[BaseTool],
        *,
        model_label: str | None = None,
        system_prompt: str = _SYSTEM_PROMPT,
    ) -> None:
        if not tools:
            raise InternalError("AgentAdapter 至少需要一个工具")
        self._model = model
        self._tools = tools
        self._tool_names = {tool.name for tool in tools}
        self._tools_by_name = {tool.name: tool for tool in tools}
        self._model_label = model_label or _model_label(model)
        self._graph = self._build(system_prompt)

    @property
    def tool_names(self) -> frozenset[str]:
        return frozenset(self._tool_names)

    @property
    def model_label(self) -> str:
        return self._model_label

    def _build(self, system_prompt: str) -> Any:
        key = _profile_key(self._model)
        register_harness_profile(
            key,
            HarnessProfile(
                excluded_tools=_BUILTIN_TOOL_NAMES,
                general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
            ),
        )
        try:
            graph = create_deep_agent(
                model=self._model,
                tools=list(self._tools),
                system_prompt=system_prompt,
                middleware=[_NoBuiltinFilesystemMiddleware()],
            )
        except Exception as exc:  # noqa: BLE001 - wrap framework construction failures
            raise AgentError(
                f"无法构建 DeepAgents 图: {exc}",
                detail={"traceback": traceback.format_exc()},
            ) from exc
        self._verify_tool_node(graph)
        return graph

    def _verify_tool_node(self, graph: Any) -> None:
        try:
            node = graph.nodes["tools"]
            bound = node.bound
            tools_by_name = bound.tools_by_name
            actual = set(tools_by_name)
        except Exception as exc:  # noqa: BLE001 - contract check must not silently pass
            raise InternalError(
                f"无法检查 DeepAgents 工具节点: {exc}",
                detail={"traceback": traceback.format_exc()},
            ) from exc
        if actual != self._tool_names:
            raise InternalError(
                "DeepAgents 工具节点不符合白名单；拒绝启动以避免内置工具绕过路径策略",
                detail={
                    "expected": sorted(self._tool_names),
                    "actual": sorted(actual),
                    "unexpected": sorted(actual - self._tool_names),
                    "missing": sorted(self._tool_names - actual),
                },
            )
        for name, actual_tool in tools_by_name.items():
            expected_tool = self._tools_by_name[name]
            if actual_tool is expected_tool:
                continue
            actual_func = getattr(actual_tool, "func", None)
            expected_func = getattr(expected_tool, "func", None)
            if actual_func is not expected_func:
                raise InternalError(
                    f"工具节点中的 {name} 不是 DCA Tool Layer 注册的实现；拒绝启动",
                    detail={"tool": name, "expected": type(expected_tool).__name__},
                )

    def run(
        self,
        task: str,
        *,
        session_id: str,
        cancel_token: CancelToken,
        max_steps: int = 20,
    ) -> AgentRunResult:
        if cancel_token.is_set():
            raise CancelledError("任务开始前已取消")
        recursion_limit = max(10, max_steps * 3 + 5)
        try:
            result = self._graph.invoke(
                {"messages": [HumanMessage(content=task)]},
                config={"recursion_limit": recursion_limit},
            )
        except GraphRecursionError as exc:
            raise BudgetExhausted(
                f"达到最大步数限制（max_steps={max_steps}）",
                detail={"session_id": session_id},
            ) from exc
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 - map every framework/model failure
            raise AgentError(
                f"Agent 执行失败: {exc}",
                retriable=False,
                detail={"session_id": session_id, "traceback": traceback.format_exc()},
            ) from exc
        if cancel_token.is_set():
            raise CancelledError(f"任务已取消（{cancel_token.reason}）")

        messages = result.get("messages", []) if isinstance(result, dict) else []
        final_message = _final_text(messages)
        tool_calls = tuple(
            call["name"]
            for message in messages
            if isinstance(message, AIMessage)
            for call in message.tool_calls
        )
        steps = sum(1 for message in messages if isinstance(message, AIMessage))
        tool_errors = tuple(
            str(message.content)
            for message in messages
            if isinstance(message, ToolMessage) and message.status == "error"
        )
        return AgentRunResult(
            final_message=final_message,
            steps=max(steps, 1),
            tool_calls=tool_calls,
            model_label=self._model_label,
            tool_errors=tool_errors,
        )


def _final_text(messages: list[BaseMessage]) -> str:
    for message in reversed(messages):
        if not isinstance(message, AIMessage):
            continue
        if message.tool_calls:
            continue
        content = message.content
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict) and block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
            return "\n".join(parts).strip()
    return ""


def _model_label(model: str | BaseChatModel) -> str:
    if isinstance(model, str):
        return model
    return f"{type(model).__module__}.{type(model).__name__}"


def _profile_key(model: str | BaseChatModel) -> str:
    if isinstance(model, str):
        return model
    provider: str | None = None
    try:
        params = model._get_ls_params()
    except (AttributeError, TypeError, NotImplementedError):
        params = None
    if isinstance(params, dict):
        value = params.get("ls_provider")
        if isinstance(value, str) and value:
            provider = value
    identifier = getattr(model, "model_name", None) or getattr(model, "model", None)
    if provider and isinstance(identifier, str) and identifier:
        return f"{provider}:{identifier}"
    if isinstance(identifier, str) and ":" in identifier:
        return identifier
    if provider:
        return provider
    raise InternalError(
        "自定义聊天模型必须暴露 provider/identifier（_get_ls_params().ls_provider 与 "
        "model_name），否则无法保证 DeepAgents 内置工具被排除"
    )
