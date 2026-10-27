from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from langchain_core.messages import AIMessage
from tests.support import AllowAll, DenyAll, ScriptedModel

from dca.cli.main import main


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
