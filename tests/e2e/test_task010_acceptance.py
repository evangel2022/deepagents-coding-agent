"""Task 010: independent CLI end-to-end acceptance with a scripted model.

The model is a controlled test double.  The workspace, file edits, Diff, test
subprocess and independent acceptance test are real.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from langchain_core.messages import AIMessage
from tests.support import AllowAll, ScriptedModel

from dca.cli.main import main


def _python(*args: str) -> list[str]:
    return [sys.executable, "-m", *args]


def _run_pytest(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _python("pytest", "-q", *args),
        cwd=project,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "calc_demo"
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
    (project / "tests" / "test_acceptance.py").write_text(
        "from calc import add\n\n\ndef test_add_negative_numbers():\n    assert add(10, 7) == 17\n",
        encoding="utf-8",
    )
    (project / "pyproject.toml").write_text(
        '[project]\nname = "calc-demo"\nversion = "0.1.0"\n\n'
        '[tool.pytest.ini_options]\npythonpath = ["."]\ntestpaths = ["tests"]\n'
        'addopts = "-p no:cacheprovider"\n',
        encoding="utf-8",
    )
    return project


def test_task010_cli_repairs_bug_and_independent_acceptance_passes(tmp_path: Path, capsys) -> None:
    project = _project(tmp_path)

    baseline = _run_pytest(project)
    assert baseline.returncode != 0
    assert "failed" in (baseline.stdout + baseline.stderr).lower()

    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "read_file",
                        "args": {"path": "calc.py"},
                        "id": "read-source",
                    },
                    {
                        "name": "read_file",
                        "args": {"path": "tests/test_calc.py"},
                        "id": "read-test",
                    },
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {
                            "path": "calc.py",
                            "mode": "replace",
                            "old_string": "return a - b  # deliberate bug",
                            "new_string": "return a + b  # fixed",
                        },
                        "id": "edit-source",
                    }
                ],
            ),
            AIMessage(content="fixed the calculator bug"),
        ]
    )

    code = main(
        [
            "change",
            "fix the calculator addition bug",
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
    captured = capsys.readouterr()
    assert code == 0
    report = json.loads(captured.out)
    assert report["passed"] is True
    assert report["status"] == "passed"
    assert report["plan"]["changes"][0]["path"] == "calc.py"
    assert report["plan"]["changes"][0]["evidence"]
    assert report["changes"]["changes"][0]["path"] == "calc.py"
    assert report["changes"]["changes"][0]["planned"] is True
    assert "+    return a + b  # fixed" in report["changes"]["changes"][0]["diff"]
    assert report["verification"][0]["status"] == "passed"
    assert report["verification"][0]["exit_code"] == 0
    assert report["verification"][0]["argv"][-3:] == ["-m", "pytest", "-q"]

    for stage in ("planning", "planned", "modifying", "reviewing", "verifying", "completed"):
        assert stage in captured.err

    final_source = (project / "calc.py").read_text(encoding="utf-8")
    assert "return a + b  # fixed" in final_source

    acceptance = _run_pytest(project, "tests/test_acceptance.py")
    assert acceptance.returncode == 0, acceptance.stdout + acceptance.stderr
