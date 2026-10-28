"""Task 010 CLI failure-path acceptance tests.

These tests use the real CLI wiring and real temporary workspaces.  The model is
a deterministic test double; no real provider is available in this environment.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from langchain_core.messages import AIMessage
from tests.support import AllowAll, DenyAll, ScriptedModel

from dca.cli.main import main


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "calc_failure"
    project.mkdir()
    (project / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b  # deliberate bug\n",
        encoding="utf-8",
    )
    (project / "tests").mkdir()
    (project / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    (project / "pyproject.toml").write_text(
        '[project]\nname = "calc-failure"\nversion = "0.1.0"\n\n'
        '[tool.pytest.ini_options]\npythonpath = ["."]\ntestpaths = ["tests"]\n'
        'addopts = "-p no:cacheprovider"\n',
        encoding="utf-8",
    )
    return project


def _edit(path: str, old: str, new: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "edit_file",
                "args": {
                    "path": path,
                    "mode": "replace",
                    "old_string": old,
                    "new_string": new,
                },
                "id": "edit-1",
            }
        ],
    )


def test_empty_task_and_missing_workspace_are_usage_errors(tmp_path: Path) -> None:
    assert main(["change", "--cwd", str(tmp_path)]) == 2

    model = ScriptedModel(responses=[AIMessage(content="unused")])
    assert (
        main(
            ["change", "do work", "--cwd", str(tmp_path / "does-not-exist")],
            model=model,
            approval_handler=AllowAll(),
        )
        == 2
    )


def test_empty_project_cannot_plan_and_returns_failure(tmp_path: Path) -> None:
    project = tmp_path / "empty"
    project.mkdir()
    model = ScriptedModel(responses=[AIMessage(content="unused")])
    code = main(
        ["change", "add a feature", "--cwd", str(project)],
        model=model,
        approval_handler=AllowAll(),
    )
    assert code == 4


def test_real_test_failure_is_reported_as_failure(tmp_path: Path, capsys) -> None:
    project = _project(tmp_path)
    model = ScriptedModel(
        responses=[
            _edit("calc.py", "return a - b  # deliberate bug", "return a * b  # wrong"),
            AIMessage(content="done"),
        ]
    )
    code = main(
        [
            "change",
            "fix add",
            "--cwd",
            str(project),
            "--allow-file",
            "calc.py",
            "--max-repairs",
            "0",
            "--non-interactive",
        ],
        model=model,
        approval_handler=AllowAll(),
    )
    assert code == 4
    report = json.loads(capsys.readouterr().out)
    assert report["passed"] is False
    assert report["status"] == "failed"
    assert report["verification"][0]["status"] == "failed"
    assert report["verification"][0]["exit_code"] != 0


def test_unknown_tool_call_is_reported_as_failure(tmp_path: Path, capsys) -> None:
    project = tmp_path / "unknown"
    project.mkdir()
    target = project / "hello.txt"
    target.write_text("original\n", encoding="utf-8")
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "execute",
                        "args": {"command": "whoami"},
                        "id": "unknown-1",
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
            str(project),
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
    assert code == 4
    assert target.read_text(encoding="utf-8") == "original\n"
    output = capsys.readouterr().out
    assert '"passed": false' in output


def test_denied_write_is_not_executed(tmp_path: Path, capsys) -> None:
    project = tmp_path / "denied"
    project.mkdir()
    target = project / "hello.txt"
    target.write_text("original\n", encoding="utf-8")
    model = ScriptedModel(
        responses=[
            _edit("hello.txt", "original", "mutated"),
            AIMessage(content="done"),
        ]
    )
    code = main(
        [
            "change",
            "change hello",
            "--cwd",
            str(project),
            "--allow-file",
            "hello.txt",
            "--verify-command",
            f"{sys.executable} -c print(1)",
            "--max-repairs",
            "0",
            "--non-interactive",
        ],
        model=model,
        approval_handler=DenyAll(),
    )
    assert code == 4
    assert target.read_text(encoding="utf-8") == "original\n"
    output = capsys.readouterr().out
    assert '"passed": false' in output
