"""Policy evaluation and the human approval gate.

Only this service returns ALLOW / DENY / ASK / ERROR.  Tools call it before any
side effect; Workspace/Execution never change policy.  Approval decisions are
bound to a canonical ``args_hash`` and a tool-call id, cached only in this
service, and never exposed to the model.  Timeout, cancellation, and channel
failure all fail closed.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from dca.config import DEFAULT_APPROVAL_TIMEOUT_S
from dca.events import EventBus
from dca.services.policy import Policy, TestCommand
from dca.services.workspace import ResolvedPath


class Decision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"
    ERROR = "error"


@dataclass(frozen=True)
class ApprovalRequest:
    tool: str
    tool_call_id: str
    args_hash: str
    args: dict[str, Any]
    risk: str
    details: str
    path: str | None = None
    argv: tuple[str, ...] | None = None
    cwd: str | None = None
    approval_id: str = ""
    session_id: str = ""
    workspace_root: str = ""


@dataclass(frozen=True)
class ApprovalResponse:
    allowed: bool
    remember: bool = False
    source: str = "user"
    reason: str = ""


class ApprovalHandler(Protocol):
    """Human-facing approval channel.

    Implementations must not modify the request or execute anything.  Returning
    an allow only produces a decision; the Tool Layer still performs the
    operation afterwards.
    """

    def decide(self, request: ApprovalRequest) -> ApprovalResponse: ...


@dataclass(frozen=True)
class PermissionResult:
    decision: Decision
    reason: str
    source: str
    args_hash: str
    approval_elapsed_ms: int = 0


_READ_TOOLS = {"read_file", "search", "codebase"}
_WRITE_TOOLS = {"edit_file"}
_EXEC_TOOLS = {"run_command", "run_tests"}

# Risk classification is not a sandbox.  It ensures that an allow-list cannot
# silently turn a shell interpreter or an obvious network client into an
# unattended execution path.
_SHELL_EXECUTABLES = {
    "cmd",
    "cmd.exe",
    "powershell",
    "powershell.exe",
    "pwsh",
    "pwsh.exe",
    "bash",
    "sh",
    "zsh",
    "wsl",
    "cscript",
    "cscript.exe",
    "wscript",
    "wscript.exe",
    "mshta",
    "mshta.exe",
    "rundll32",
    "rundll32.exe",
}
_NETWORK_EXECUTABLES = {
    "curl",
    "curl.exe",
    "wget",
    "wget.exe",
    "ssh",
    "ssh.exe",
    "scp",
    "scp.exe",
    "sftp",
    "sftp.exe",
    "ftp",
    "ftp.exe",
    "nc",
    "ncat",
    "telnet",
    "telnet.exe",
    "invoke-webrequest",
    "invoke-restmethod",
}


class PermissionService:
    def __init__(
        self,
        policy: Policy,
        events: EventBus,
        *,
        approval: ApprovalHandler | None = None,
        interactive: bool = True,
        approval_timeout_s: float = DEFAULT_APPROVAL_TIMEOUT_S,
        read_only: bool = False,
        workspace_root: str | None = None,
    ) -> None:
        self.policy = policy
        self._events = events
        self._approval = approval
        self._interactive = interactive
        self._approval_timeout_s = approval_timeout_s
        self.read_only = read_only
        self._workspace_root = workspace_root or ""
        self._cache: set[tuple[str, str]] = set()
        self._cache_lock = threading.Lock()
        self._denied_operations: set[str] = set()

    def test_command(self, command_id: str) -> TestCommand | None:
        return self.policy.test_command(command_id)

    def evaluate(
        self,
        tool: str,
        args: dict[str, Any],
        *,
        resolved: ResolvedPath | None = None,
        argv: tuple[str, ...] | None = None,
        cwd: str | None = None,
        tool_call_id: str = "",
        cancel_token: Any = None,
    ) -> PermissionResult:
        if tool not in _READ_TOOLS | _WRITE_TOOLS | _EXEC_TOOLS:
            return self._error(tool, args, "unknown_tool", "未知工具")
        args_hash = args_hash_of(args)
        fingerprint = self._operation_fingerprint(tool, args, argv, cwd)
        if fingerprint and fingerprint in self._denied_operations:
            self._events.emit(
                "security.operation_denied",
                {
                    "tool": tool,
                    "tool_call_id": tool_call_id,
                    "reason": "previously_denied",
                    "fingerprint": fingerprint,
                },
            )
            return self._deny(
                tool,
                args,
                "previously_denied",
                "同一执行/写入操作此前已被拒绝，本会话不再自动执行",
                args_hash=args_hash,
            )

        if tool in _READ_TOOLS:
            if resolved is None:
                return self._error(tool, args, "missing_path", "工具缺少已解析路径")
            if resolved.protected_rule is not None:
                return self._deny(
                    tool,
                    args,
                    "protected_path",
                    f"受保护路径（{resolved.protected_rule}）",
                    args_hash=args_hash,
                )
            return PermissionResult(Decision.ALLOW, "workspace_read", "policy", args_hash)

        if tool in _WRITE_TOOLS:
            if resolved is None:
                return self._error(tool, args, "missing_path", "工具缺少已解析路径")
            if resolved.protected_rule is not None:
                return self._deny(
                    tool,
                    args,
                    "protected_path",
                    f"受保护路径（{resolved.protected_rule}）",
                    args_hash=args_hash,
                )
            if self.read_only:
                return self._deny(tool, args, "read_only", "只读模式禁止写入", args_hash=args_hash)
            return self._ask(
                tool,
                args,
                args_hash,
                risk="将修改工作区文件；当前没有操作系统级沙箱",
                details=f"路径: {resolved.logical}",
                path=str(resolved.logical),
                tool_call_id=tool_call_id,
                cancel_token=cancel_token,
            )

        if self.read_only:
            return self._deny(tool, args, "read_only", "只读模式禁止执行命令", args_hash=args_hash)
        if not argv:
            return self._error(tool, args, "missing_argv", "工具缺少 argv")
        if _is_shell_argv(argv) and not self.policy.allow_shell:
            return self._ask(
                tool,
                args,
                args_hash,
                risk="SHELL INTERPRETER: 当前没有操作系统级沙箱；解释器可绕过简单命令过滤",
                details="命令 (argv): " + json.dumps(list(argv), ensure_ascii=False),
                argv=argv,
                cwd=cwd,
                tool_call_id=tool_call_id,
                cancel_token=cancel_token,
            )
        if _is_network_argv(argv) and not self.policy.allow_network:
            return self._ask(
                tool,
                args,
                args_hash,
                risk="NETWORK CLIENT: 当前没有网络隔离；可能发起外部网络访问/数据外传",
                details="命令 (argv): " + json.dumps(list(argv), ensure_ascii=False),
                argv=argv,
                cwd=cwd,
                tool_call_id=tool_call_id,
                cancel_token=cancel_token,
            )
        if self.policy.allows_argv(argv):
            return PermissionResult(Decision.ALLOW, "command_allowlist", "policy", args_hash)
        return self._ask(
            tool,
            args,
            args_hash,
            risk="将启动子进程；当前没有操作系统级沙箱，已批准的命令可访问工作区外资源",
            details="命令 (argv): " + json.dumps(list(argv), ensure_ascii=False),
            argv=argv,
            cwd=cwd,
            tool_call_id=tool_call_id,
            cancel_token=cancel_token,
        )

    def _ask(
        self,
        tool: str,
        args: dict[str, Any],
        args_hash: str,
        *,
        risk: str,
        details: str,
        tool_call_id: str,
        path: str | None = None,
        argv: tuple[str, ...] | None = None,
        cwd: str | None = None,
        cancel_token: Any = None,
    ) -> PermissionResult:
        key = (tool, args_hash)
        with self._cache_lock:
            if key in self._cache:
                return PermissionResult(Decision.ALLOW, "session_cache", "cache", args_hash)
        if not self._interactive or self._approval is None:
            self._remember_denial(tool, args, argv, cwd, "approval_unavailable")
            return self._deny(
                tool,
                args,
                "approval_unavailable",
                "需要人工审批，但当前没有可用的交互审批通道",
                args_hash=args_hash,
            )
        if cancel_token is not None and cancel_token.is_set():
            return self._deny(tool, args, "cancelled", "审批前已取消", args_hash=args_hash)

        request = ApprovalRequest(
            tool=tool,
            tool_call_id=tool_call_id or _local_call_id(),
            args_hash=args_hash,
            args=args,
            risk=risk,
            details=details,
            path=path,
            argv=argv,
            cwd=cwd,
            approval_id=f"ap-{uuid.uuid4().hex[:16]}",
            session_id=self._events.session_id,
            workspace_root=self._workspace_root,
        )
        self._events.emit(
            "approval.requested",
            {
                "approval_id": request.approval_id,
                "tool": tool,
                "tool_call_id": request.tool_call_id,
                "args_hash": args_hash,
                "args": _approval_args(args),
                "risk": risk,
                "details": details,
                "path": path,
                "argv": list(argv) if argv else None,
                "cwd": cwd,
                "session_id": self._events.session_id,
                "workspace_root": self._workspace_root,
                "expires_in_s": self._approval_timeout_s,
            },
        )
        started = time.monotonic()
        outcome = self._wait_for_approval(request, cancel_token)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if outcome is None:
            cancelled = cancel_token is not None and cancel_token.is_set()
            reason = "cancelled" if cancelled else "approval_timeout"
            message = "审批被取消" if cancelled else "审批超时或通道关闭"
            self._remember_denial(tool, args, argv, cwd, reason)
            self._events.emit(
                "approval.resolved",
                {
                    "tool": tool,
                    "tool_call_id": request.tool_call_id,
                    "approval_id": request.approval_id,
                    "decision": "deny",
                    "source": "cancel" if cancelled else "timeout",
                    "reason": reason,
                    "elapsed_ms": elapsed_ms,
                },
            )
            return self._deny(
                tool,
                args,
                reason,
                message,
                args_hash=args_hash,
                elapsed_ms=elapsed_ms,
            )
        if isinstance(outcome, BaseException):
            self._remember_denial(tool, args, argv, cwd, "approval_error")
            self._events.emit(
                "approval.resolved",
                {
                    "tool": tool,
                    "tool_call_id": request.tool_call_id,
                    "approval_id": request.approval_id,
                    "decision": "deny",
                    "source": "error",
                    "reason": f"approval_error: {outcome}",
                    "elapsed_ms": elapsed_ms,
                },
            )
            return self._deny(
                tool,
                args,
                "approval_error",
                f"审批通道异常: {outcome}",
                args_hash=args_hash,
                elapsed_ms=elapsed_ms,
            )
        if outcome.allowed:
            if cancel_token is not None and cancel_token.is_set():
                return self._deny(
                    tool,
                    args,
                    "cancelled",
                    "审批完成后、执行前收到取消",
                    args_hash=args_hash,
                    elapsed_ms=elapsed_ms,
                )
            current_hash = args_hash_of(args)
            if current_hash != args_hash:
                self._remember_denial(tool, args, argv, cwd, "approval_mismatch")
                self._events.emit(
                    "approval.mismatch",
                    {
                        "tool": tool,
                        "tool_call_id": request.tool_call_id,
                        "approval_id": request.approval_id,
                        "expected_hash": args_hash,
                        "actual_hash": current_hash,
                    },
                )
                self._events.emit(
                    "approval.resolved",
                    {
                        "tool": tool,
                        "tool_call_id": request.tool_call_id,
                        "approval_id": request.approval_id,
                        "decision": "deny",
                        "source": "mismatch",
                        "reason": "approval_mismatch",
                        "elapsed_ms": elapsed_ms,
                    },
                )
                return self._deny(
                    tool,
                    args,
                    "approval_mismatch",
                    "审批参数在执行前发生变化，拒绝执行",
                    args_hash=args_hash,
                    elapsed_ms=elapsed_ms,
                )
            if outcome.remember:
                with self._cache_lock:
                    self._cache.add(key)
            self._events.emit(
                "approval.resolved",
                {
                    "tool": tool,
                    "tool_call_id": request.tool_call_id,
                    "approval_id": request.approval_id,
                    "decision": "allow",
                    "source": outcome.source,
                    "reason": outcome.reason,
                    "elapsed_ms": elapsed_ms,
                },
            )
            return PermissionResult(
                Decision.ALLOW,
                outcome.reason or "user_approved",
                outcome.source,
                args_hash,
                elapsed_ms,
            )
        self._events.emit(
            "approval.resolved",
            {
                "tool": tool,
                "tool_call_id": request.tool_call_id,
                "approval_id": request.approval_id,
                "decision": "deny",
                "source": outcome.source,
                "reason": outcome.reason or "user_denied",
                "elapsed_ms": elapsed_ms,
            },
        )
        self._remember_denial(tool, args, argv, cwd, "user_denied")
        return self._deny(
            tool,
            args,
            "user_denied",
            outcome.reason or "用户拒绝",
            args_hash=args_hash,
            elapsed_ms=elapsed_ms,
        )

    def _wait_for_approval(
        self, request: ApprovalRequest, cancel_token: Any
    ) -> ApprovalResponse | BaseException | None:
        if self._approval is None:
            return None
        results: queue.Queue[ApprovalResponse | BaseException] = queue.Queue(maxsize=1)

        def worker() -> None:
            try:
                results.put(self._approval.decide(request))  # type: ignore[union-attr]
            except BaseException as exc:  # noqa: BLE001 - hand any channel failure to the caller
                results.put(exc)

        thread = threading.Thread(target=worker, name="dca-approval", daemon=True)
        thread.start()
        deadline = time.monotonic() + self._approval_timeout_s
        while True:
            if cancel_token is not None and cancel_token.is_set():
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                return results.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue

    def _remember_denial(
        self,
        tool: str,
        args: dict[str, Any],
        argv: tuple[str, ...] | None,
        cwd: str | None,
        reason: str,
    ) -> None:
        fingerprint = self._operation_fingerprint(tool, args, argv, cwd)
        if not fingerprint:
            return
        self._denied_operations.add(fingerprint)
        self._events.emit(
            "security.operation_denied",
            {
                "tool": tool,
                "reason": reason,
                "fingerprint": fingerprint,
            },
        )

    @staticmethod
    def _operation_fingerprint(
        tool: str,
        args: dict[str, Any],
        argv: tuple[str, ...] | None,
        cwd: str | None,
    ) -> str | None:
        if tool in _EXEC_TOOLS and argv:
            env_extra = args.get("env_extra")
            canonical = json.dumps(
                {
                    "argv": list(argv),
                    "cwd": cwd or "",
                    "env": env_extra if isinstance(env_extra, dict) else {},
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
            return "exec:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        if tool in _WRITE_TOOLS:
            return "write:" + args_hash_of(args)
        return None

    def _deny(
        self,
        tool: str,
        args: dict[str, Any],
        reason: str,
        message: str,
        *,
        args_hash: str | None = None,
        elapsed_ms: int = 0,
    ) -> PermissionResult:
        del tool
        return PermissionResult(
            Decision.DENY,
            f"{message} [{reason}]",
            "policy",
            args_hash or args_hash_of(args),
            elapsed_ms,
        )

    def _error(
        self, tool: str, args: dict[str, Any], reason: str, message: str
    ) -> PermissionResult:
        del tool
        return PermissionResult(
            Decision.ERROR,
            f"{message} [{reason}]",
            "policy",
            args_hash_of(args),
        )


def _is_shell_argv(argv: tuple[str, ...]) -> bool:
    return os.path.basename(argv[0]).casefold() in _SHELL_EXECUTABLES


def _is_network_argv(argv: tuple[str, ...]) -> bool:
    return os.path.basename(argv[0]).casefold() in _NETWORK_EXECUTABLES


def args_hash_of(args: dict[str, Any]) -> str:
    canonical = json.dumps(
        args, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _approval_args(args: dict[str, Any]) -> dict[str, Any]:
    """Keep approval events useful without writing whole file contents."""

    safe: dict[str, Any] = {}
    for key, value in args.items():
        if key in {"old_string", "new_string"}:
            safe[key] = f"<{len(str(value))} chars>"
        elif key == "env_extra" and isinstance(value, dict):
            safe[key] = sorted(str(name) for name in value)
        else:
            safe[key] = value
    return safe


def _local_call_id() -> str:
    return f"local-{threading.get_ident()}-{time.monotonic_ns()}"


def empty_args() -> dict[str, Any]:
    return {}
