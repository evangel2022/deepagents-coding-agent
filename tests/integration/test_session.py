from __future__ import annotations

import json
import sys
from pathlib import Path

from langchain_core.messages import AIMessage
from tests.support import AllowAll, DenyAll, ScriptedModel

from dca.session import SessionConfig, SessionStatus, TaskSessionManager


def _events(result):
    assert result.audit_path is not None
    return [
        json.loads(line)
        for line in result.audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_session_read_edit_and_diff(workspace: Path) -> None:
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "hello.txt"}, "id": "c1"}],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {
                            "path": "hello.txt",
                            "mode": "replace",
                            "old_string": "world",
                            "new_string": "DCA",
                        },
                        "id": "c2",
                    }
                ],
            ),
            AIMessage(content="changed hello.txt"),
        ]
    )
    result = TaskSessionManager().run(
        SessionConfig(
            task="change hello",
            workspace_root=workspace,
            model=model,
            approval_handler=AllowAll(),
            interactive=True,
            session_timeout_s=60,
        )
    )
    assert result.status is SessionStatus.COMPLETED
    assert result.exit_code == 0
    assert result.final_message == "changed hello.txt"
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hello\nDCA\n"
    assert len(result.changes) == 1
    assert result.changes[0].path == "hello.txt"
    assert "+DCA" in result.changes[0].diff
    assert result.audit_path is not None and result.audit_path.exists()
    events = _events(result)
    assert sum(event["type"] == "session.completed" for event in events) == 1
    assert sum(event["type"] == "workspace.diff" for event in events) == 1
    diff_event = next(event for event in events if event["type"] == "workspace.diff")
    assert "diff" not in diff_event["payload"]
    assert diff_event["payload"]["diff_recorded"] is False


def test_session_denies_protected_write(workspace: Path) -> None:
    (workspace / ".env").write_text("SECRET=original\n", encoding="utf-8")
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {"path": ".env", "mode": "overwrite", "new_string": "SECRET=x\n"},
                        "id": "c1",
                    }
                ],
            ),
            AIMessage(content="could not edit protected file"),
        ]
    )
    result = TaskSessionManager().run(
        SessionConfig(
            task="edit env",
            workspace_root=workspace,
            model=model,
            approval_handler=AllowAll(),
            interactive=True,
            session_timeout_s=60,
        )
    )
    assert result.status is SessionStatus.COMPLETED
    assert result.denials == 1
    assert (workspace / ".env").read_text(encoding="utf-8") == "SECRET=original\n"
    events = _events(result)
    assert any(event["type"] == "tool.denied" for event in events)
    assert not any(event["type"] == "approval.requested" for event in events)


def test_unapproved_command_never_executes(workspace: Path) -> None:
    marker = workspace / "marker.txt"
    command = (
        sys.executable,
        "-c",
        "from pathlib import Path; Path('marker.txt').write_text('ran')",
    )
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "run_command", "args": {"argv": list(command)}, "id": "c1"}],
            ),
            AIMessage(content="command was denied"),
        ]
    )
    result = TaskSessionManager().run(
        SessionConfig(
            task="run",
            workspace_root=workspace,
            model=model,
            approval_handler=DenyAll(),
            interactive=True,
            session_timeout_s=60,
        )
    )
    assert result.status is SessionStatus.COMPLETED
    assert result.denials == 1
    assert not marker.exists()
    events = _events(result)
    assert any(event["type"] == "tool.denied" for event in events)


def test_approved_command_executes_but_is_not_sandboxed(workspace: Path, outside: Path) -> None:
    marker = outside / "approved-child.txt"
    command = (
        sys.executable,
        "-c",
        f"from pathlib import Path; Path({str(marker)!r}).write_text('ran'); print('ran')",
    )
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "run_command", "args": {"argv": list(command)}, "id": "c1"}],
            ),
            AIMessage(content="command ran"),
        ]
    )
    result = TaskSessionManager().run(
        SessionConfig(
            task="run",
            workspace_root=workspace,
            model=model,
            approval_handler=AllowAll(),
            interactive=True,
            session_timeout_s=60,
        )
    )
    assert result.status is SessionStatus.COMPLETED
    assert marker.exists()
    assert any(event["type"] == "tool.exec.stdout" for event in _events(result))


def test_model_failure_produces_single_failed_terminal(workspace: Path) -> None:
    model = ScriptedModel(responses=[])
    result = TaskSessionManager().run(
        SessionConfig(
            task="fail",
            workspace_root=workspace,
            model=model,
            approval_handler=AllowAll(),
            interactive=True,
            session_timeout_s=60,
        )
    )
    assert result.status is SessionStatus.FAILED
    assert result.exit_code == 4
    assert result.error is not None and result.error["error_type"] == "agent_error"
    events = _events(result)
    terminals = [
        event
        for event in events
        if event["type"]
        in {"session.completed", "session.cancelled", "session.failed", "session.budget_exhausted"}
    ]
    assert len(terminals) == 1
    assert terminals[0]["type"] == "session.failed"


def test_session_timeout_is_budget_exhausted(workspace: Path) -> None:
    model = ScriptedModel(responses=[AIMessage(content="late")], delay_s=0.5)
    result = TaskSessionManager().run(
        SessionConfig(
            task="slow",
            workspace_root=workspace,
            model=model,
            approval_handler=AllowAll(),
            interactive=True,
            session_timeout_s=0.01,
        )
    )
    assert result.status is SessionStatus.BUDGET_EXHAUSTED
    assert result.exit_code == 4
    assert any(event["type"] == "session.budget_exhausted" for event in _events(result))


def test_corrupt_policy_fails_closed(workspace: Path) -> None:
    (workspace / ".dca").mkdir()
    (workspace / ".dca" / "policy.toml").write_text("bad = [", encoding="utf-8")
    model = ScriptedModel(responses=[AIMessage(content="should not run")])
    result = TaskSessionManager().run(
        SessionConfig(
            task="policy",
            workspace_root=workspace,
            model=model,
            approval_handler=AllowAll(),
            interactive=True,
            session_timeout_s=60,
        )
    )
    assert result.status is SessionStatus.FAILED
    assert result.error is not None
    assert result.error["error_type"] == "policy_error"


def test_run_tests_parses_pytest_summary(workspace: Path) -> None:
    (workspace / "test_sample.py").write_text(
        "def test_ok():\n    assert True\n\n\ndef test_fail():\n    assert False\n",
        encoding="utf-8",
    )
    dca = workspace / ".dca"
    dca.mkdir()
    argv = json.dumps([sys.executable, "-m", "pytest", "-q"])
    (dca / "policy.toml").write_text(
        f"[test.commands.unit]\nargv = {argv}\ntimeout_s = 120\n", encoding="utf-8"
    )
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "run_tests", "args": {"command_id": "unit"}, "id": "c1"}],
            ),
            AIMessage(content="tests done"),
        ]
    )
    result = TaskSessionManager().run(
        SessionConfig(
            task="run tests",
            workspace_root=workspace,
            model=model,
            approval_handler=AllowAll(),
            interactive=True,
            session_timeout_s=120,
        )
    )
    assert result.status is SessionStatus.COMPLETED
    assert len(result.tests) == 1
    summary = result.tests[0].summary
    assert summary is not None
    assert summary["passed"] >= 1
    assert summary["failed"] == 1
    assert any("test_fail" in name for name in summary["failed_tests"])
    assert result.tests[0].parser == "pytest"


def test_audit_does_not_leak_secret(workspace: Path) -> None:
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "hello.txt"}, "id": "c1"}],
            ),
            AIMessage(content="done"),
        ]
    )
    result = TaskSessionManager().run(
        SessionConfig(
            task="use api_key=sk-supersecret12345",
            workspace_root=workspace,
            model=model,
            approval_handler=AllowAll(),
            interactive=True,
            session_timeout_s=60,
        )
    )
    assert result.audit_path is not None
    audit_text = result.audit_path.read_text(encoding="utf-8")
    assert "sk-supersecret12345" not in audit_text
    assert "***" in audit_text
