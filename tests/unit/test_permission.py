from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from tests.support import AllowAll, DenyAll, MutatingAllow

from dca.events import EventBus
from dca.services.execution import CancelToken, CommandSpec, ExecutionService
from dca.services.permission import (
    ApprovalResponse,
    Decision,
    PermissionService,
)
from dca.services.policy import Policy, PolicyError
from dca.services.workspace import WorkspaceService


class BlockingApproval:
    def decide(self, request):
        threading.Event().wait(5)
        return ApprovalResponse(True)


class SlowApproval:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.called = threading.Event()

    def decide(self, request):
        self.called.set()
        self.release.wait(5)
        return ApprovalResponse(True)


class RaisingApproval:
    def decide(self, request):
        raise RuntimeError("approval channel died")


class CapturingApproval:
    def __init__(self) -> None:
        self.request = None

    def decide(self, request):
        self.request = request
        return ApprovalResponse(True)


def _permission(
    workspace: Path,
    *,
    policy: Policy | None = None,
    approval=None,
    interactive: bool = True,
    timeout: float = 600,
    read_only: bool = False,
):
    bus = EventBus("test")
    service = PermissionService(
        policy or Policy(),
        bus,
        approval=approval,
        interactive=interactive,
        approval_timeout_s=timeout,
        read_only=read_only,
    )
    return WorkspaceService(workspace), service, bus


def test_approval_request_binds_session_and_workspace(workspace: Path) -> None:
    capture = CapturingApproval()
    bus = EventBus("session-1")
    service = PermissionService(
        Policy(),
        bus,
        approval=capture,
        interactive=True,
        workspace_root=str(workspace),
    )
    ws = WorkspaceService(workspace)
    result = service.evaluate(
        "edit_file",
        {"path": "hello.txt", "new_string": "x"},
        resolved=ws.resolve("hello.txt"),
        tool_call_id="call-1",
    )
    assert result.decision is Decision.ALLOW
    assert capture.request is not None
    assert capture.request.session_id == "session-1"
    assert capture.request.workspace_root == str(workspace)
    assert capture.request.args_hash


def test_read_allowed_and_protected_denied(workspace: Path) -> None:
    ws, permission, _bus = _permission(workspace)
    resolved = ws.resolve("hello.txt")
    result = permission.evaluate("read_file", {"path": "hello.txt"}, resolved=resolved)
    assert result.decision is Decision.ALLOW

    (workspace / ".env").write_text("X=1", encoding="utf-8")
    protected = ws.resolve(".env")
    denied = permission.evaluate("read_file", {"path": ".env"}, resolved=protected)
    assert denied.decision is Decision.DENY
    assert "protected_path" in denied.reason


def test_write_asks_and_allows(workspace: Path) -> None:
    approval = AllowAll()
    ws, permission, bus = _permission(workspace, approval=approval)
    result = permission.evaluate(
        "edit_file", {"path": "hello.txt", "new_string": "x"}, resolved=ws.resolve("hello.txt")
    )
    assert result.decision is Decision.ALLOW
    assert approval.calls == 1
    types = [event.type for event in bus.events]
    assert "approval.requested" in types
    assert "approval.resolved" in types


def test_read_only_denies_write_and_exec(workspace: Path) -> None:
    ws, permission, _bus = _permission(workspace, read_only=True)
    write = permission.evaluate(
        "edit_file", {"path": "hello.txt", "new_string": "x"}, resolved=ws.resolve("hello.txt")
    )
    assert write.decision is Decision.DENY
    assert "read_only" in write.reason
    command = permission.evaluate(
        "run_command", {"argv": ["git", "status"]}, argv=("git", "status"), cwd=str(workspace)
    )
    assert command.decision is Decision.DENY


def test_allowlist_bypasses_approval(workspace: Path) -> None:
    policy = Policy(allow_commands=(("git", "status"),))
    _ws, permission, _bus = _permission(workspace, policy=policy)
    result = permission.evaluate(
        "run_command", {"argv": ["git", "status"]}, argv=("git", "status"), cwd=str(workspace)
    )
    assert result.decision is Decision.ALLOW
    assert result.source == "policy"


def test_deny_does_not_execute(workspace: Path) -> None:
    approval = DenyAll()
    ws, permission, bus = _permission(workspace, approval=approval)
    result = permission.evaluate(
        "edit_file", {"path": "hello.txt", "new_string": "x"}, resolved=ws.resolve("hello.txt")
    )
    assert result.decision is Decision.DENY
    assert "user_denied" in result.reason
    assert any(event.type == "approval.resolved" for event in bus.events)


def test_non_interactive_fails_closed(workspace: Path) -> None:
    ws, permission, _bus = _permission(workspace, interactive=False, approval=None)
    result = permission.evaluate(
        "edit_file", {"path": "hello.txt", "new_string": "x"}, resolved=ws.resolve("hello.txt")
    )
    assert result.decision is Decision.DENY
    assert "approval_unavailable" in result.reason


def test_approval_timeout(workspace: Path) -> None:
    approval = SlowApproval()
    ws, permission, _bus = _permission(workspace, approval=approval, timeout=0.2)
    started = time.monotonic()
    result = permission.evaluate(
        "edit_file", {"path": "hello.txt", "new_string": "x"}, resolved=ws.resolve("hello.txt")
    )
    elapsed = time.monotonic() - started
    assert result.decision is Decision.DENY
    assert "approval_timeout" in result.reason
    assert elapsed < 2
    approval.release.set()


def test_approval_cancelled(workspace: Path) -> None:
    approval = SlowApproval()
    ws, permission, _bus = _permission(workspace, approval=approval, timeout=5)
    token = CancelToken()
    threading.Timer(0.15, token.cancel, kwargs={"reason": "user"}).start()
    result = permission.evaluate(
        "edit_file",
        {"path": "hello.txt", "new_string": "x"},
        resolved=ws.resolve("hello.txt"),
        cancel_token=token,
    )
    assert result.decision is Decision.DENY
    assert "cancelled" in result.reason
    approval.release.set()


def test_cancel_before_approval_never_calls_handler(workspace: Path) -> None:
    approval = AllowAll()
    ws, permission, _bus = _permission(workspace, approval=approval)
    token = CancelToken()
    token.cancel("user")
    result = permission.evaluate(
        "edit_file",
        {"path": "hello.txt", "new_string": "x"},
        resolved=ws.resolve("hello.txt"),
        cancel_token=token,
    )
    assert result.decision is Decision.DENY
    assert "cancelled" in result.reason
    assert approval.calls == 0


def test_approval_args_mismatch(workspace: Path) -> None:
    args = {"path": "hello.txt", "new_string": "x"}
    approval = MutatingAllow(args)
    ws, permission, bus = _permission(workspace, approval=approval)
    result = permission.evaluate("edit_file", args, resolved=ws.resolve("hello.txt"))
    assert result.decision is Decision.DENY
    assert "approval_mismatch" in result.reason
    assert any(event.type == "approval.mismatch" for event in bus.events)


def test_approval_channel_error(workspace: Path) -> None:
    ws, permission, _bus = _permission(workspace, approval=RaisingApproval())
    result = permission.evaluate(
        "edit_file", {"path": "hello.txt", "new_string": "x"}, resolved=ws.resolve("hello.txt")
    )
    assert result.decision is Decision.DENY
    assert "approval_error" in result.reason


def test_session_cache_after_remember(workspace: Path) -> None:
    approval = AllowAll(remember=True)
    ws, permission, _bus = _permission(workspace, approval=approval)
    args = {"path": "hello.txt", "new_string": "x"}
    first = permission.evaluate("edit_file", args, resolved=ws.resolve("hello.txt"))
    second = permission.evaluate("edit_file", args, resolved=ws.resolve("hello.txt"))
    assert first.decision is Decision.ALLOW
    assert second.decision is Decision.ALLOW
    assert second.source == "cache"
    assert approval.calls == 1


def test_unknown_tool_is_error(workspace: Path) -> None:
    _ws, permission, _bus = _permission(workspace)
    result = permission.evaluate("unknown_tool", {})
    assert result.decision is Decision.ERROR


def test_policy_missing_uses_strict_defaults(workspace: Path) -> None:
    policy = Policy.load(workspace)
    assert policy.allow_commands == ()
    assert policy.test_commands == {}


def test_policy_corrupt_fails_closed(workspace: Path) -> None:
    dca = workspace / ".dca"
    dca.mkdir()
    (dca / "policy.toml").write_text("not toml = [", encoding="utf-8")
    with pytest.raises(PolicyError):
        Policy.load(workspace)


def test_policy_non_boolean_shell_flag_fails_closed() -> None:
    with pytest.raises(PolicyError):
        Policy.from_mapping({"exec": {"allow_shell": "yes"}})
    with pytest.raises(PolicyError):
        Policy.from_mapping({"exec": {"allow_network": 1}})


def test_policy_allowlist_from_mapping() -> None:
    policy = Policy.from_mapping(
        {
            "exec": {"allow_commands": [["git", "status"], "pytest -q"]},
            "test": {"commands": {"unit": {"argv": ["python", "-m", "pytest", "-q"]}}},
        }
    )
    assert policy.allows_argv(("git", "status", "--short"))
    assert policy.allows_argv(("C:\\Tools\\git.exe", "status"))
    assert not policy.allows_argv(("git", "push"))
    assert policy.test_command("unit") is not None
    assert policy.test_command("unit").argv == ("python", "-m", "pytest", "-q")  # type: ignore[union-attr]


def test_shell_and_network_allowlist_are_risk_gated(workspace: Path) -> None:
    shell_policy = Policy(allow_commands=(("cmd", "/c", "echo"),))
    _ws, permission, _bus = _permission(workspace, policy=shell_policy, approval=AllowAll())
    shell = permission.evaluate(
        "run_command",
        {"argv": ["cmd", "/c", "echo", "hello"], "cwd": "."},
        argv=("cmd", "/c", "echo", "hello"),
        cwd=str(workspace),
    )
    assert shell.decision is Decision.ALLOW
    assert shell.source == "user"

    network_policy = Policy(allow_commands=(("curl", "https://example.invalid"),))
    _ws, permission, _bus = _permission(workspace, policy=network_policy, approval=AllowAll())
    network = permission.evaluate(
        "run_command",
        {"argv": ["curl", "https://example.invalid"], "cwd": "."},
        argv=("curl", "https://example.invalid"),
        cwd=str(workspace),
    )
    assert network.decision is Decision.ALLOW
    assert network.source == "user"


def test_policy_can_explicitly_enable_shell_and_network(workspace: Path) -> None:
    policy = Policy(
        allow_commands=(("cmd", "/c", "echo"), ("curl", "https://example.invalid")),
        allow_shell=True,
        allow_network=True,
    )
    _ws, permission, _bus = _permission(workspace, policy=policy)
    shell = permission.evaluate(
        "run_command",
        {"argv": ["cmd", "/c", "echo"], "cwd": "."},
        argv=("cmd", "/c", "echo"),
        cwd=str(workspace),
    )
    assert shell.decision is Decision.ALLOW
    assert shell.source == "policy"
    network = permission.evaluate(
        "run_command",
        {"argv": ["curl", "https://example.invalid"], "cwd": "."},
        argv=("curl", "https://example.invalid"),
        cwd=str(workspace),
    )
    assert network.decision is Decision.ALLOW
    assert network.source == "policy"


def test_shell_and_network_do_not_auto_allow_in_noninteractive_mode(workspace: Path) -> None:
    policy = Policy(allow_commands=(("cmd", "/c", "echo"), ("curl", "https://example.invalid")))
    _ws, permission, _bus = _permission(workspace, policy=policy, interactive=False, approval=None)
    shell = permission.evaluate(
        "run_command",
        {"argv": ["cmd", "/c", "echo"], "cwd": "."},
        argv=("cmd", "/c", "echo"),
        cwd=str(workspace),
    )
    network = permission.evaluate(
        "run_command",
        {"argv": ["curl", "https://example.invalid"], "cwd": "."},
        argv=("curl", "https://example.invalid"),
        cwd=str(workspace),
    )
    assert shell.decision is Decision.DENY
    assert network.decision is Decision.DENY


def test_denied_execution_cannot_be_retried_through_another_tool(workspace: Path) -> None:
    denial = DenyAll()
    _ws, permission, bus = _permission(workspace, approval=denial)
    argv = ("python", "-c", "print(1)")
    args = {"argv": list(argv), "cwd": "."}
    first = permission.evaluate(
        "run_command", args, argv=argv, cwd=str(workspace), tool_call_id="c1"
    )
    assert first.decision is Decision.DENY
    assert denial.calls == 1
    second = permission.evaluate(
        "run_tests",
        {"command_id": "same"},
        argv=argv,
        cwd=str(workspace),
        tool_call_id="c2",
    )
    assert second.decision is Decision.DENY
    assert "previously_denied" in second.reason
    assert denial.calls == 1
    assert any(event.type == "security.operation_denied" for event in bus.events)


def test_secret_environment_override_is_rejected(workspace: Path) -> None:
    result = ExecutionService(workspace).run(
        CommandSpec(
            argv=("python", "-c", "print(1)"),
            cwd=workspace,
            env_extra={"OPENAI_API_KEY": "must-not-pass"},
        )
    )
    assert result.status == "error"
    assert result.error_type == "invalid_env"


def test_protected_credential_paths(workspace: Path) -> None:
    ws = WorkspaceService(workspace)
    _ws, permission, _bus = _permission(workspace)
    for relative in (
        ".ssh/id_rsa",
        ".aws/credentials",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "secret.p12",
        "secret.pfx",
    ):
        target = workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("secret", encoding="utf-8")
        resolved = ws.resolve(relative)
        assert resolved.protected_rule is not None
        result = permission.evaluate("read_file", {"path": relative}, resolved=resolved)
        assert result.decision is Decision.DENY
