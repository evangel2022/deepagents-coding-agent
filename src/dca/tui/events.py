"""TUI-facing event model and adapter from the existing EventBus.

The adapter maps only events the kernel actually emits.  It does not invent
assistant token deltas: the current adapter uses ``graph.invoke`` and therefore
emits the final assistant message in ``session.completed``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from dca.events import Event
from dca.workflow import WorkflowProgress


class TuiEventKind(StrEnum):
    USER_MESSAGE = "user_message"
    ASSISTANT_MESSAGE = "assistant_message"
    ASSISTANT_DELTA = "assistant_delta"
    TOOL_STARTED = "tool_started"
    TOOL_PROGRESS = "tool_progress"
    TOOL_COMPLETED = "tool_completed"
    TOOL_FAILED = "tool_failed"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_RESOLVED = "approval_resolved"
    DIFF = "diff"
    TURN_COMPLETED = "turn_completed"
    TURN_FAILED = "turn_failed"
    TURN_CANCELLED = "turn_cancelled"
    STATUS = "status"


@dataclass(frozen=True)
class TuiEvent:
    kind: TuiEventKind
    text: str = ""
    tool: str = ""
    details: dict[str, Any] = field(default_factory=dict)


class TuiEventSink:
    """Translate real DCA events into UI events.

    The sink may be called from a worker thread by ``TaskSessionManager``.
    Consumers are responsible for marshalling the resulting ``TuiEvent`` onto
    the UI thread.
    """

    def __init__(self, on_event: Callable[[TuiEvent], None]) -> None:
        self._on_event = on_event
        self.session_id = ""
        self.turn_id = ""
        self.last_diffs: list[dict[str, str]] = []

    def _emit(self, kind: TuiEventKind, text: str = "", **details: Any) -> None:
        self._on_event(TuiEvent(kind, text=text, details=details))

    def on_dca_event(self, event: Event) -> None:
        payload = event.payload
        event_type = event.type
        if event_type == "session.started":
            self.session_id = str(payload.get("session_id") or event.session_id)
            self.turn_id = event.turn_id
            self._emit(
                TuiEventKind.STATUS,
                "agent started",
                state="running",
                session_id=self.session_id,
                turn_id=self.turn_id,
            )
            return
        if event_type == "turn.created":
            self.turn_id = str(payload.get("turn_id") or event.turn_id)
            return
        if event_type == "tool.started":
            tool = str(payload.get("tool") or "")
            self._emit(TuiEventKind.TOOL_STARTED, f"{tool} started", tool=tool)
            return
        if event_type in {"tool.completed", "tool.finished"}:
            tool = str(payload.get("tool") or "")
            summary = payload.get("summary")
            text = _compact(summary)
            self._emit(
                TuiEventKind.TOOL_COMPLETED,
                text or f"{tool} completed",
                tool=tool,
                summary=summary,
            )
            return
        if event_type in {"tool.failed", "tool.denied"}:
            tool = str(payload.get("tool") or "")
            message = str(payload.get("message") or payload.get("reason") or "failed")
            self._emit(
                TuiEventKind.TOOL_FAILED,
                f"{tool}: {message}",
                tool=tool,
                error_type=payload.get("error_type"),
            )
            return
        if event_type == "approval.requested":
            self._emit(
                TuiEventKind.APPROVAL_REQUIRED,
                str(payload.get("risk") or "approval required"),
                tool=payload.get("tool"),
                path=payload.get("path"),
                argv=payload.get("argv"),
                cwd=payload.get("cwd"),
                approval_id=payload.get("approval_id"),
            )
            return
        if event_type == "approval.resolved":
            self._emit(
                TuiEventKind.APPROVAL_RESOLVED,
                str(payload.get("decision") or "resolved"),
                source=payload.get("source"),
                reason=payload.get("reason"),
            )
            return
        if event_type == "workspace.diff":
            path = str(payload.get("path") or "")
            diff = str(payload.get("diff") or "")
            self.last_diffs.append({"path": path, "diff": diff})
            self._emit(
                TuiEventKind.DIFF,
                f"{path} +{payload.get('added_lines', 0)} -{payload.get('removed_lines', 0)}",
                path=path,
                diff=diff,
            )
            return
        if event_type == "test.finished":
            summary = payload.get("summary") or {}
            self._emit(
                TuiEventKind.TOOL_COMPLETED,
                f"test {payload.get('command_id')} exit={payload.get('exit_code')} {summary}",
                tool="run_tests",
                summary=summary,
            )
            return
        if event_type == "session.completed":
            final_message = str(payload.get("final_message") or "")
            if final_message:
                self._emit(TuiEventKind.ASSISTANT_MESSAGE, final_message)
            self._emit(
                TuiEventKind.TURN_COMPLETED,
                "completed",
                steps=payload.get("steps"),
                tool_calls=payload.get("tool_calls"),
            )
            return
        if event_type == "session.cancelled":
            self._emit(
                TuiEventKind.TURN_CANCELLED,
                str(payload.get("reason") or "cancelled"),
            )
            return
        if event_type in {"session.failed", "session.budget_exhausted", "turn.failed"}:
            message = str(
                payload.get("message")
                or payload.get("error_type")
                or payload.get("reason")
                or "failed"
            )
            self._emit(TuiEventKind.TURN_FAILED, message, event_type=event_type)
            return
        if event_type == "turn.completed":
            self._emit(TuiEventKind.TURN_COMPLETED, "turn completed")
            return
        if event_type == "turn.cancelled":
            self._emit(TuiEventKind.TURN_CANCELLED, "turn cancelled")
            return

    def on_workflow_progress(self, progress: WorkflowProgress) -> None:
        self._emit(
            TuiEventKind.STATUS,
            progress.message,
            state=progress.stage.value,
            **progress.details,
        )

    def on_assistant_delta(self, text: str) -> None:
        self._emit(TuiEventKind.ASSISTANT_DELTA, text)


def _compact(value: Any, limit: int = 240) -> str:
    if value is None:
        return ""
    text = str(value).replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"
