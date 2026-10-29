"""Session lifecycle: build services, drive the agent once, emit one terminal event.

There is no checkpoint/resume in this kernel.  The JSONL event log is the audit
trail, not a resumable state snapshot.  The session timeout is a watchdog: it
cancels pending approvals and kills running commands, but a model request that
is already in flight cannot be interrupted mid-call.
"""

from __future__ import annotations

import json
import os
import threading
import traceback
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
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
    DuplicateRequest,
    IllegalTransition,
    UnsafeResumeError,
    WorkspaceMismatch,
)
from dca.events import Event, EventBus, JsonlRecorder
from dca.events.recorder import EventRecorder
from dca.persistence import (
    ApprovalStatus,
    CheckpointStore,
    TurnRecord,
    TurnStatus,
)
from dca.services.execution import ExecutionService
from dca.services.permission import ApprovalHandler, PermissionService
from dca.services.policy import Policy
from dca.services.workspace import WorkspaceService
from dca.session.service import SessionService
from dca.tools import ToolContext, build_tools
from dca.tools.scope import WriteScope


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
    lifecycle: SessionService | None = None
    assistant_delta: Callable[[str], None] | None = None
    session_id: str | None = None
    turn_id: str | None = None
    request_id: str | None = None
    resume: bool = False
    write_scope: WriteScope | None = None
    allowed_tools: frozenset[str] | None = None
    cancel_token: CancelToken | None = None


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
    turn_id: str = ""
    checkpoint_id: str | None = None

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
        lifecycle = config.lifecycle
        checkpoint_store: CheckpointStore | None = None
        lease_owner: str | None = None
        turn: TurnRecord | None = None
        model_label = config.model_label or _model_label(config.model)
        session_id = config.session_id or f"s-{uuid.uuid4().hex[:12]}"
        turn_id = config.turn_id or ""

        if lifecycle is None:
            workspace = WorkspaceService(config.workspace_root)
            audit_path = workspace.root / ".dca" / "sessions" / session_id / "events.jsonl"
            start_seq = 0
        else:
            workspace = WorkspaceService(config.workspace_root)
            if os.path.normcase(str(lifecycle.workspace.root)) != os.path.normcase(
                str(workspace.root)
            ):
                raise WorkspaceMismatch(
                    "SessionService 与运行配置的工作区不一致",
                    detail={
                        "service_root": str(lifecycle.workspace.root),
                        "config_root": str(workspace.root),
                    },
                )
            if config.resume:
                if not config.session_id or not config.turn_id:
                    raise DcaError("恢复 Turn 必须同时提供 session_id 和 turn_id")
                loaded = lifecycle.load_session(config.session_id)
                workspace = loaded.workspace
                session_id = config.session_id
                turn_id = config.turn_id
                turn = lifecycle.get_turn(turn_id)
                if turn.status is not TurnStatus.INTERRUPTED:
                    raise IllegalTransition(
                        f"只有 interrupted Turn 可以恢复，当前为 {turn.status.value}",
                        detail={"turn_id": turn_id, "status": turn.status.value},
                    )
                audit_path = workspace.root / ".dca" / "sessions" / session_id / "events.jsonl"
                checkpoint_path = (
                    workspace.root / ".dca" / "sessions" / session_id / "checkpoints.sqlite"
                )
                checkpoint_store = CheckpointStore(checkpoint_path, require_existing=True)
                if turn.checkpoint_version:
                    checkpoint_store.validate(turn_id, expected_version=turn.checkpoint_version)
                else:
                    checkpoint_store.validate(turn_id)
                lease_owner = f"pid-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                lifecycle.acquire_turn_lease(turn_id, owner=lease_owner)
                try:
                    lifecycle.store.expire_pending_approvals(turn_id, "resume")
                    turn = lifecycle.transition(turn_id, TurnStatus.RUNNING)
                    turn = lifecycle.store.increment_resume(turn_id)
                except Exception:
                    lifecycle.release_turn_lease(turn_id, owner=lease_owner)
                    raise
                start_seq = _last_event_seq(audit_path) if audit_path.exists() else 0
            else:
                session = lifecycle.create_session(
                    model_label=model_label,
                    security_level=config.security_level,
                    config_snapshot={
                        "security_level": config.security_level.value,
                        "model_label": model_label,
                        "max_steps": config.max_steps,
                        "read_only": config.read_only,
                        "approval_timeout_s": config.approval_timeout_s,
                    },
                    request_id=config.request_id,
                )
                session_id = session.session_id
                turn = lifecycle.create_turn(
                    session_id, task=config.task, request_id=config.request_id
                )
                turn_id = turn.turn_id
                if turn.status is not TurnStatus.QUEUED:
                    raise DuplicateRequest(
                        "相同 request_id 的 Turn 已存在，拒绝重复提交",
                        detail={
                            "session_id": session_id,
                            "turn_id": turn_id,
                            "status": turn.status.value,
                        },
                    )
                audit_path = workspace.root / ".dca" / "sessions" / session_id / "events.jsonl"
                checkpoint_path = (
                    workspace.root / ".dca" / "sessions" / session_id / "checkpoints.sqlite"
                )
                checkpoint_store = CheckpointStore(checkpoint_path)
                lifecycle.store.set_runner_pid(turn_id, os.getpid())
                turn = lifecycle.transition(turn_id, TurnStatus.RUNNING)
                start_seq = _last_event_seq(audit_path) if audit_path.exists() else 0

        audit_degraded = False
        recorder: JsonlRecorder | None = None
        try:
            recorder = JsonlRecorder(audit_path)
        except OSError:
            audit_degraded = True
        bus = EventBus(
            session_id,
            cast("EventRecorder | None", recorder),
            turn_id=turn_id,
            start_seq=start_seq,
        )
        if audit_degraded:
            bus.audit_degraded = True
            bus.audit_degraded_reason = f"无法写入审计日志: {audit_path}"
        collector = _Collector()
        bus.subscribe(collector.on_event)
        if lifecycle is not None:
            bus.subscribe(_lifecycle_subscriber(lifecycle, turn_id))
        if config.event_subscriber is not None:
            bus.subscribe(config.event_subscriber)
        token = config.cancel_token or CancelToken()
        timer: threading.Timer | None = None
        cancel_stop = threading.Event()
        cancel_watcher: threading.Thread | None = None
        if lifecycle is not None:

            def watch_cancel() -> None:
                while not cancel_stop.wait(0.25):
                    try:
                        reason = lifecycle.store.cancel_reason(turn_id)
                    except DcaError:
                        return
                    if reason:
                        token.cancel(reason)
                        return

            cancel_watcher = threading.Thread(
                target=watch_cancel, name="dca-cancel-watcher", daemon=True
            )
            cancel_watcher.start()
        result: SessionResult
        event_type = ""
        payload: dict[str, Any] = {}
        status = SessionStatus.FAILED
        exit_code = EXIT_FAILURE
        final_message = ""
        steps = 0
        tool_calls: tuple[str, ...] = ()
        error: dict[str, Any] | None = None
        checkpoint_id: str | None = None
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
                    "session_id": session_id,
                    "turn_id": turn_id,
                },
            )
            if lifecycle is not None:
                if config.resume:
                    bus.emit(
                        "turn.resumed",
                        {
                            "turn_id": turn_id,
                            "resume_count": turn.resume_count if turn else 0,
                            "thread_id": turn_id,
                        },
                    )
                else:
                    bus.emit(
                        "turn.created",
                        {
                            "turn_id": turn_id,
                            "request_id": config.request_id,
                            "task": config.task,
                            "model": model_label,
                        },
                    )
                    bus.emit(
                        "turn.started",
                        {
                            "turn_id": turn_id,
                            "thread_id": turn_id,
                            "runner_pid": os.getpid(),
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
                workspace_root=str(workspace.root),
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
                write_scope=config.write_scope,
                allowed_tools=config.allowed_tools,
            )
            tools = build_tools(context)
            adapter = AgentAdapter(
                config.model,
                tools,
                model_label=config.model_label,
                checkpointer=checkpoint_store.saver if checkpoint_store is not None else None,
            )
            bus.emit(
                "agent.progress",
                {"stage": "agent_start", "thread_id": turn_id or None},
            )
            allow_tool_node = False
            if config.resume and turn_id:
                info = adapter.resume_info(turn_id)
                if "tools" in info.next_nodes:
                    if not _resume_tool_node_is_safe(lifecycle, turn_id, info.pending_tool_calls):
                        raise UnsafeResumeError(
                            "checkpoint 停在工具节点，但没有 pending/expired 审批"
                            "证明副作用尚未开始；拒绝自动恢复",
                            detail={
                                "thread_id": turn_id,
                                "next": list(info.next_nodes),
                                "pending_tools": [name for name, _ in info.pending_tool_calls],
                            },
                        )
                    allow_tool_node = True
            run = adapter.run(
                config.task,
                session_id=session_id,
                cancel_token=token,
                max_steps=config.max_steps,
                thread_id=turn_id or None,
                resume=config.resume,
                allow_tool_node=allow_tool_node,
                assistant_delta=config.assistant_delta,
            )
            bus.emit(
                "agent.progress",
                {"stage": "agent_finished", "steps": run.steps, "resumed": run.resumed},
            )
            if lifecycle is not None and checkpoint_store is not None:
                ref = checkpoint_store.validate(turn_id)
                checkpoint_id = run.checkpoint_id or ref.checkpoint_id
                lifecycle.set_checkpoint(
                    turn_id,
                    thread_id=turn_id,
                    checkpoint_id=checkpoint_id,
                    checkpoint_ns=ref.checkpoint_ns,
                    path=checkpoint_store.path,
                    version=ref.version,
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
                "checkpoint_id": checkpoint_id,
                "resumed": run.resumed,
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
            cancel_stop.set()
            if cancel_watcher is not None:
                cancel_watcher.join(timeout=1)
            changes, tests, denials = collector.snapshot()
            if lifecycle is not None and turn is not None and turn_id:
                if checkpoint_store is not None and checkpoint_id is None:
                    try:
                        ref = checkpoint_store.validate(turn_id)
                        checkpoint_id = ref.checkpoint_id
                        lifecycle.set_checkpoint(
                            turn_id,
                            thread_id=turn_id,
                            checkpoint_id=checkpoint_id,
                            checkpoint_ns=ref.checkpoint_ns,
                            path=checkpoint_store.path,
                            version=ref.version,
                        )
                    except DcaError:
                        # A failed/cancelled turn may not have a checkpoint.
                        # Do not turn a completed run into a success claim.
                        pass
                target = _turn_status_for_session(status)
                turn_event = {
                    TurnStatus.COMPLETED: "turn.completed",
                    TurnStatus.FAILED: "turn.failed",
                    TurnStatus.CANCELLED: "turn.cancelled",
                }.get(target, "turn.failed")
                try:
                    lifecycle.transition(
                        turn_id,
                        target,
                        error_type=(error or {}).get("error_type"),
                        error_message=(error or {}).get("message"),
                        error_detail=(error or {}).get("detail"),
                    )
                    bus.emit(
                        turn_event,
                        {
                            "turn_id": turn_id,
                            "status": target.value,
                            "checkpoint_id": checkpoint_id,
                            "error_type": (error or {}).get("error_type"),
                            "message": (error or {}).get("message"),
                            "reason": token.reason if token.is_set() else None,
                        },
                    )
                except IllegalTransition:
                    # A remote cancel or recovery may have already finalized it.
                    pass
                finally:
                    try:
                        lifecycle.store.set_runner_pid(turn_id, None)
                        if lease_owner is not None:
                            lifecycle.release_turn_lease(turn_id, owner=lease_owner)
                    except DcaError:
                        pass
            if event_type:
                payload.setdefault("denials", denials)
                payload.setdefault("changes", len(changes))
                payload.setdefault("tests", len(tests))
                payload.setdefault("turn_id", turn_id)
                payload.setdefault("checkpoint_id", checkpoint_id)
                bus.emit(event_type, payload)
            bus.close()
            if checkpoint_store is not None:
                checkpoint_store.close()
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
                turn_id=turn_id,
                checkpoint_id=checkpoint_id,
            )
        return result


def _turn_status_for_session(status: SessionStatus) -> TurnStatus:
    if status is SessionStatus.COMPLETED:
        return TurnStatus.COMPLETED
    if status is SessionStatus.CANCELLED:
        return TurnStatus.CANCELLED
    return TurnStatus.FAILED


def _last_event_seq(path: Path) -> int:
    if not path.exists():
        return 0
    last = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            last = max(last, int(json.loads(line)["seq"]))
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            raise DcaError(f"审计日志损坏，拒绝恢复: {path}", error_type="audit_corrupt") from exc
    return last


def _approval_expires_at(event: Event) -> str | None:
    seconds = event.payload.get("expires_in_s")
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return None
    try:
        base = datetime.fromisoformat(event.ts.replace("Z", "+00:00"))
    except ValueError:
        base = datetime.now(UTC)
    return (
        (base + timedelta(seconds=float(seconds)))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _resume_tool_node_is_safe(
    lifecycle: SessionService | None,
    turn_id: str,
    pending: tuple[tuple[str, str], ...],
) -> bool:
    if lifecycle is None or not pending:
        return False
    approvals = {approval.tool_call_id: approval for approval in lifecycle.list_approvals(turn_id)}
    for tool_name, call_id in pending:
        # Reading/searching has no external side effect and is safe to replay.
        if tool_name in {"read_file", "search"}:
            continue
        approval = approvals.get(call_id)
        if approval is None:
            return False
        # A pending approval, or one expired by crash recovery, proves the
        # side effect had not been allowed when the process stopped. The
        # resumed tool call still goes through current permission checks and
        # asks for a fresh approval; it is not auto-approved.
        if approval.status is ApprovalStatus.PENDING:
            continue
        if approval.status is ApprovalStatus.EXPIRED and approval.source == "recovery":
            continue
        return False
    return True


def _lifecycle_subscriber(lifecycle: SessionService, turn_id: str) -> Callable[[Event], None]:
    def on_event(event: Event) -> None:
        if not turn_id:
            return
        payload = event.payload
        approval_id = payload.get("approval_id")
        if not approval_id:
            return
        try:
            if event.type == "approval.requested":
                lifecycle.record_approval(
                    approval_id=str(approval_id),
                    session_id=event.session_id,
                    turn_id=turn_id,
                    tool_call_id=str(payload.get("tool_call_id", "")),
                    tool=str(payload.get("tool", "")),
                    args_hash=str(payload.get("args_hash", "")),
                    args_summary=payload.get("args") or {},
                    risk=str(payload.get("risk", "")),
                    expires_at=_approval_expires_at(event),
                )
                lifecycle.transition(turn_id, TurnStatus.WAITING_APPROVAL)
            elif event.type == "approval.resolved":
                decision = payload.get("decision")
                source = str(payload.get("source", "user"))
                reason = payload.get("reason")
                if decision == "allow":
                    approval_status = ApprovalStatus.ALLOWED
                elif source in {"cancel", "cancelled"}:
                    approval_status = ApprovalStatus.CANCELLED
                elif source == "timeout":
                    approval_status = ApprovalStatus.EXPIRED
                elif source in {"error", "mismatch"}:
                    approval_status = ApprovalStatus.ERROR
                else:
                    approval_status = ApprovalStatus.DENIED
                lifecycle.resolve_approval(
                    str(approval_id),
                    status=approval_status,
                    source=source,
                    reason=str(reason) if reason is not None else None,
                )
                lifecycle.transition(turn_id, TurnStatus.RUNNING)
        except (DcaError, IllegalTransition):
            # Event history is authoritative; a lifecycle writer must not break
            # the execution path.  The missing/conflicting record is visible in
            # the audit events and can be diagnosed without auto-resuming.
            return

    return on_event


def _model_label(model: str | BaseChatModel) -> str:
    if isinstance(model, str):
        return model
    return f"{type(model).__module__}.{type(model).__name__}"
