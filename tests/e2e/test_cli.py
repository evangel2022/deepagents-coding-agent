from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from langchain_core.messages import AIMessage
from tests.support import AllowAll, DenyAll, ScriptedModel

from dca.cli.main import main
from dca.persistence import TurnStatus
from dca.session import SessionService


def _edit_task(workspace: Path, approvals) -> int:
    model = ScriptedModel(
        responses=[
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
                        "id": "c1",
                    }
                ],
            ),
            AIMessage(content="changed hello.txt"),
        ]
    )
    return main(
        ["run", "change hello", "--cwd", str(workspace), "--max-steps", "5"],
        model=model,
        approval_handler=approvals,
    )


def test_cli_e2e_edit_returns_diff(workspace: Path, capsys) -> None:
    code = _edit_task(workspace, AllowAll())
    captured = capsys.readouterr()
    assert code == 0
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hello\nDCA\n"
    assert "文件变更摘要" in captured.out
    assert "--- a/hello.txt" in captured.out
    assert "+DCA" in captured.out
    assert "安全等级: L1" in captured.err
    audit_files = list((workspace / ".dca" / "sessions").glob("*/events.jsonl"))
    assert len(audit_files) == 1
    lines = audit_files[0].read_text(encoding="utf-8").splitlines()
    assert all(json.loads(line) for line in lines)


def test_cli_e2e_denied_command(workspace: Path, capsys) -> None:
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
            AIMessage(content="denied"),
        ]
    )
    code = main(
        ["run", "run", "--cwd", str(workspace), "--max-steps", "5"],
        model=model,
        approval_handler=DenyAll(),
    )
    captured = capsys.readouterr()
    assert code == 0
    assert not marker.exists()
    assert "拒绝的操作: 1" in captured.out
    assert "[denied]" in captured.err


def test_cli_read_only_denies_edit(workspace: Path, capsys) -> None:
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {"path": "hello.txt", "mode": "overwrite", "new_string": "x\n"},
                        "id": "c1",
                    }
                ],
            ),
            AIMessage(content="read only"),
        ]
    )
    code = main(
        ["run", "edit", "--cwd", str(workspace), "--read-only", "--max-steps", "5"],
        model=model,
        approval_handler=AllowAll(),
    )
    assert code == 0
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hello\nworld\n"
    assert "拒绝的操作: 1" in capsys.readouterr().out


def test_cli_model_failure_exit_code(workspace: Path) -> None:
    model = ScriptedModel(responses=[])
    code = main(
        ["run", "fail", "--cwd", str(workspace)],
        model=model,
        approval_handler=AllowAll(),
    )
    assert code == 4


def test_doctor_subprocess_uses_utf8(workspace: Path) -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "dca", "doctor", "--cwd", str(workspace)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert completed.returncode == 0
    assert "[ok] deepagents" in completed.stdout
    assert "安全等级: L1" in completed.stdout


def test_cli_persists_session_and_exposes_queries(workspace: Path, capsys) -> None:
    assert _edit_task(workspace, AllowAll()) == 0
    service = SessionService(workspace)
    sessions = service.list_sessions()
    assert len(sessions) == 1
    session = sessions[0]
    turns = service.list_turns(session.session_id)
    assert len(turns) == 1
    assert turns[0].status is TurnStatus.COMPLETED
    events = [
        json.loads(line)
        for line in Path(turns[0].checkpoint_path)
        .parent.joinpath("events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line
    ]
    assert any(event["type"] == "turn.created" for event in events)
    assert any(event["type"] == "turn.completed" for event in events)
    assert all(event["event_id"] for event in events)
    assert all(event["turn_id"] == turns[0].turn_id for event in events)

    assert main(["session", "list", "--cwd", str(workspace)]) == 0
    output = capsys.readouterr().out
    assert session.session_id in output
    assert main(["session", "show", session.session_id, "--cwd", str(workspace)]) == 0
    show_output = capsys.readouterr().out
    assert turns[0].turn_id in show_output

    # A completed turn is terminal and cannot be resumed.
    assert main(["resume", turns[0].turn_id, "--cwd", str(workspace)]) == 4


def test_cli_cancel_and_recover_commands(workspace: Path, capsys) -> None:
    service = SessionService(workspace)
    session = service.create_session(model_label="test:model", request_id="cli-cancel-s")
    turn = service.create_turn(session.session_id, task="cancel me", request_id="cli-cancel-t")
    service.transition(turn.turn_id, TurnStatus.RUNNING)

    assert main(["cancel", turn.turn_id, "--cwd", str(workspace)]) == 0
    assert service.store.cancel_reason(turn.turn_id) == "user"
    capsys.readouterr()

    assert main(["session", "recover", session.session_id, "--cwd", str(workspace)]) == 0
    assert service.get_turn(turn.turn_id).status is TurnStatus.INTERRUPTED
    capsys.readouterr()

    assert main(["cancel", turn.turn_id, "--cwd", str(workspace)]) == 0
    assert service.get_turn(turn.turn_id).status is TurnStatus.CANCELLED


def test_cli_change_runs_plan_diff_verification_loop(workspace: Path, capsys) -> None:
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {
                            "path": "hello.txt",
                            "mode": "replace",
                            "old_string": "world",
                            "new_string": "changed",
                        },
                        "id": "change-1",
                    }
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    code = main(
        [
            "change",
            "change hello",
            "--cwd",
            str(workspace),
            "--allow-file",
            "hello.txt",
            "--verify-command",
            f"{sys.executable} -c print(1)",
            "--max-repairs",
            "0",
            "--non-interactive",
        ],
        model=model,
        approval_handler=AllowAll(),
    )
    assert code == 0
    output = capsys.readouterr().out
    assert '"passed": true' in output
    assert "hello.txt" in output
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hello\nchanged\n"
