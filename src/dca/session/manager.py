"""Session lifecycle: build services, drive the agent once, emit one terminal event.

There is no checkpoint/resume in this kernel.  The JSONL event log is the audit
trail, not a resumable state snapshot.  The session timeout is a watchdog: it
cancels pending approvals and kills running commands, but a model request that
is already in flight cannot be interrupted mid-call.
"""

from __future__ import annotations

import threading
import traceback
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

from langchain_core.language_models import BaseChatModel

from dca.agent import AgentAdapter
from dca.cancel import CancelToken
from dca.config import (
    DEFAULT_APPROVAL_TIMEOUT_S,
    DEFAULT_COMMAND_TIMEOUT_S,
    DEFAULT_MAX_STEPS,
    DEFAULT_SESSION_TIMEOUT_S,
    DEFAULT_TEST_TIMEOUT_S,
    SecurityLevel,
)
from dca.errors import (
    EXIT_CANCELLED,
    EXIT_FAILURE,
    EXIT_OK,
    BudgetExhausted,
    CancelledError,
    DcaError,
)
from dca.events import Event, EventBus, JsonlRecorder
from dca.events.recorder import EventRecorder
from dca.services.execution import ExecutionService
from dca.services.permission import ApprovalHandler, PermissionService
from dca.services.policy import Policy
from dca.services.workspace import WorkspaceService
from dca.tools import ToolContext, build_tools


class SessionStatus(StrEnum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    BUDGET_EXHAUSTED = "budget_exhausted"


@dataclass(frozen=True)
class ChangeRecord:
    path: str
    diff: str
    added_lines: int
    removed_lines: int
    created: bool
    sha256_before: str | None
    sha256_after: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "diff": self.diff,
            "added_lines": self.added_lines,
            "removed_lines": self.removed_lines,
            "created": self.created,
            "sha256_before": self.sha256_before,
            "sha256_after": self.sha256_after,
        }


@dataclass(frozen=True)
class TestRunRecord:
    command_id: str
    argv: tuple[str, ...]
    exit_code: int | None
    summary: dict[str, Any] | None
    parser: str
    timed_out: bool
    cancelled: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "argv": list(self.argv),
            "exit_code": self.exit_code,
            "summary": self.summary,
            "parser": self.parser,
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
        }


@dataclass(frozen=True)
class SessionConfig:
    task: str
    workspace_root: Path
    model: str | BaseChatModel
    security_level: SecurityLevel = SecurityLevel.L1
    max_steps: int = DEFAULT_MAX_STEPS
    session_timeout_s: float = DEFAULT_SESSION_TIMEOUT_S
    approval_timeout_s: float = DEFAULT_APPROVAL_TIMEOUT_S
    command_timeout_s: float = DEFAULT_COMMAND_TIMEOUT_S
    test_timeout_s: float = DEFAULT_TEST_TIMEOUT_S
    read_only: bool = False
    interactive: bool = True
    approval_handler: ApprovalHandler | None = None
    model_label: str | None = None
    event_subscriber: Callable[[Event], None] | None = None


@dataclass(frozen=True)
class SessionResult:
    session_id: str
    status: SessionStatus
    exit_code: int
    final_message: str
    changes: tuple[ChangeRecord, ...]
    tests: tuple[TestRunRecord, ...]
    denials: int
    steps: int
    tool_calls: tuple[str, ...]
    audit_path: Path | None
    audit_degraded: bool
    model_label: str
    error: dict[str, Any] | None = None

    @property
    def succeeded(self) -> bool:
        return self.status is SessionStatus.COMPLETED


@dataclass
class _Collector:
    changes: list[ChangeRecord] = field(default_factory=list)
    tests: list[TestRunRecord] = field(default_factory=list)
    denials: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def on_event(self, event: Event) -> None:
        with self.lock:
            if event.type == "workspace.diff":
                payload = event.payload
                self.changes.append(
                    ChangeRecord(
                        path=str(payload.get("path", "")),
                        diff=str(payload.get("diff", "")),
                        added_lines=int(payload.get("added_lines", 0)),
                        removed_lines=int(payload.get("removed_lines", 0)),
                        created=bool(payload.get("created", False)),
                        sha256_before=payload.get("sha256_before"),
                        sha256_after=str(payload.get("sha256_after", "")),
                    )
                )
            elif event.type == "test.finished":
                payload = event.payload
                self.tests.append(
                    TestRunRecord(
                        command_id=str(payload.get("command_id", "")),
                        argv=tuple(payload.get("argv", [])),
                        exit_code=payload.get("exit_code"),
                        summary=payload.get("summary"),
                        parser=str(payload.get("parser", "raw")),
                        timed_out=bool(payload.get("timed_out", False)),
                        cancelled=bool(payload.get("cancelled", False)),
                    )
                )
            elif event.type == "tool.denied":
                self.denials += 1

    def snapshot(self) -> tuple[tuple[ChangeRecord, ...], tuple[TestRunRecord, ...], int]:
        with self.lock:
            return tuple(self.changes), tuple(self.tests), self.denials


class TaskSessionManager:
    def run(self, config: SessionConfig) -> SessionResult:
        session_id = f"s-{uuid.uuid4().hex[:12]}"
        workspace = WorkspaceService(config.workspace_root)
        audit_path = workspace.root / ".dca" / "sessions" / session_id / "events.jsonl"
        audit_degraded = False
        recorder: JsonlRecorder | None = None
        try:
            recorder = JsonlRecorder(audit_path)
        except OSError:
            audit_degraded = True
        bus = EventBus(session_id, cast("EventRecorder | None", recorder))
        if audit_degraded:
            bus.audit_degraded = True
            bus.audit_degraded_reason = f"无法写入审计日志: {audit_path}"
        collector = _Collector()
        bus.subscribe(collector.on_event)
        if config.event_subscriber is not None:
            bus.subscribe(config.event_subscriber)
        token = CancelToken()
        timer: threading.Timer | None = None
        model_label = config.model_label or _model_label(config.model)
        result: SessionResult
        event_type = ""
        payload: dict[str, Any] = {}
        status = SessionStatus.FAILED
        exit_code = EXIT_FAILURE
        final_message = ""
        steps = 0
        tool_calls: tuple[str, ...] = ()
        error: dict[str, Any] | None = None
        trace_id = uuid.uuid4().hex[:12]
        try:
            bus.emit(
                "session.started",
                {
                    "task": config.task,
                    "workspace_root": str(workspace.root),
                    "real_root": str(workspace.root),
                    "security_level": config.security_level.value,
                    "os_isolation": False,
                    "network_isolation": False,
                    "model": model_label,
                    "audit_path": str(audit_path) if recorder is not None else None,
                    "read_only": config.read_only,
                },
            )
            if audit_degraded:
                bus.emit(
                    "audit.degraded",
                    {"reason": bus.audit_degraded_reason, "audit_path": str(audit_path)},
                )
            if config.session_timeout_s > 0:
                timer = threading.Timer(
                    config.session_timeout_s, token.cancel, kwargs={"reason": "session_timeout"}
                )
                timer.daemon = True
                timer.start()

            policy = Policy.load(workspace.root)
            permission = PermissionService(
                policy,
                bus,
                approval=config.approval_handler,
                interactive=config.interactive,
                approval_timeout_s=config.approval_timeout_s,
                read_only=config.read_only,
            )
            execution = ExecutionService(workspace.root)
            context = ToolContext(
                workspace=workspace,
                permission=permission,
                execution=execution,
                events=bus,
                session_id=session_id,
                cancel_token=token,
                command_timeout_s=config.command_timeout_s,
                test_timeout_s=config.test_timeout_s,
            )
            tools = build_tools(context)
            adapter = AgentAdapter(
                config.model,
                tools,
                model_label=config.model_label,
            )
            run = adapter.run(
                config.task,
                session_id=session_id,
                cancel_token=token,
                max_steps=config.max_steps,
            )
            status = SessionStatus.COMPLETED
            exit_code = EXIT_OK
            final_message = run.final_message
            steps = run.steps
            tool_calls = run.tool_calls
            event_type = "session.completed"
            payload = {
                "reason": "agent_finished",
                "final_message": final_message,
                "steps": steps,
                "tool_calls": list(tool_calls),
                "tool_errors": list(run.tool_errors),
            }
        except BudgetExhausted as exc:
            status = SessionStatus.BUDGET_EXHAUSTED
            exit_code = EXIT_FAILURE
            error = exc.to_dict()
            event_type = "session.budget_exhausted"
            payload = {"limit": config.max_steps, "used": steps, "message": exc.message}
        except CancelledError as exc:
            if token.reason == "session_timeout":
                status = SessionStatus.BUDGET_EXHAUSTED
                exit_code = EXIT_FAILURE
                event_type = "session.budget_exhausted"
                payload = {
                    "limit": config.session_timeout_s,
                    "used": config.session_timeout_s,
                    "message": "会话超时",
                }
            else:
                status = SessionStatus.CANCELLED
                exit_code = EXIT_CANCELLED
                event_type = "session.cancelled"
                payload = {"reason": token.reason, "at_state": "running"}
            error = exc.to_dict()
        except KeyboardInterrupt:
            token.cancel("user")
            status = SessionStatus.CANCELLED
            exit_code = EXIT_CANCELLED
            event_type = "session.cancelled"
            payload = {"reason": "user", "at_state": "running"}
            error = {"error_type": "cancelled", "message": "用户取消", "retriable": False}
        except DcaError as exc:
            status = SessionStatus.FAILED
            exit_code = EXIT_FAILURE
            error = exc.to_dict()
            event_type = "session.failed"
            payload = {
                "error_type": exc.error_type,
                "message": exc.message,
                "trace_id": trace_id,
                "detail": exc.detail,
            }
        except Exception as exc:  # noqa: BLE001 - the CLI must always get one terminal event
            status = SessionStatus.FAILED
            exit_code = EXIT_FAILURE
            error = {
                "error_type": "internal_error",
                "message": str(exc),
                "retriable": False,
                "detail": {"traceback": traceback.format_exc()},
            }
            event_type = "session.failed"
            payload = {
                "error_type": "internal_error",
                "message": str(exc),
                "trace_id": trace_id,
                "detail": {"traceback": traceback.format_exc()},
            }
        finally:
            if timer is not None:
                timer.cancel()
            changes, tests, denials = collector.snapshot()
            if event_type:
                payload.setdefault("denials", denials)
                payload.setdefault("changes", len(changes))
                payload.setdefault("tests", len(tests))
                bus.emit(event_type, payload)
            bus.close()
            result = SessionResult(
                session_id=session_id,
                status=status,
                exit_code=exit_code,
                final_message=final_message,
                changes=changes,
                tests=tests,
                denials=denials,
                steps=steps,
                tool_calls=tool_calls,
                audit_path=audit_path if recorder is not None else None,
                audit_degraded=bus.audit_degraded,
                model_label=model_label,
                error=error,
            )
        return result


def _model_label(model: str | BaseChatModel) -> str:
    if isinstance(model, str):
        return model
    return f"{type(model).__module__}.{type(model).__name__}"
