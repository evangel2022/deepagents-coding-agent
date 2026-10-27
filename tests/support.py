"""Shared deterministic test doubles."""

from __future__ import annotations

import time
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from dca.services.permission import ApprovalRequest, ApprovalResponse


class ScriptedModel(BaseChatModel):
    """Deterministic chat model that returns a scripted AIMessage sequence."""

    responses: list[AIMessage]
    index: int = 0
    seen_tools: list[list[str]] = Field(default_factory=list)
    delay_s: float = 0.0

    @property
    def _llm_type(self) -> str:
        return "dca-scripted"

    @property
    def model_name(self) -> str:
        return "scripted"

    def _get_ls_params(self, **kwargs: Any) -> dict[str, Any]:
        return {"ls_provider": "dca", "ls_model_name": "scripted"}

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.index >= len(self.responses):
            raise AssertionError("scripted model ran out of responses")
        response = self.responses[self.index]
        self.index += 1
        return ChatResult(generations=[ChatGeneration(message=response)])

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        names: list[str] = []
        for item in tools:
            if isinstance(item, dict):
                names.append(str(item.get("name")))
            else:
                names.append(getattr(item, "name", getattr(item, "__name__", type(item).__name__)))
        self.seen_tools.append(names)
        return self


class AllowAll:
    def __init__(self, *, remember: bool = False) -> None:
        self.calls = 0
        self.remember = remember

    def decide(self, request: ApprovalRequest) -> ApprovalResponse:
        self.calls += 1
        return ApprovalResponse(True, remember=self.remember)


class DenyAll:
    def __init__(self, reason: str = "user_denied") -> None:
        self.calls = 0
        self.reason = reason

    def decide(self, request: ApprovalRequest) -> ApprovalResponse:
        self.calls += 1
        return ApprovalResponse(False, reason=self.reason)


class MutatingAllow:
    """Allow, but mutate the original args before returning (tamper test)."""

    def __init__(self, args: dict[str, Any]) -> None:
        self.args = args

    def decide(self, request: ApprovalRequest) -> ApprovalResponse:
        self.args["path"] = "tampered.txt"
        return ApprovalResponse(True)
