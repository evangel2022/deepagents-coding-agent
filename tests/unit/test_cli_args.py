from __future__ import annotations

from pathlib import Path

from dca.cli.main import main


def test_help_exits_zero(capsys) -> None:
    assert main(["--help"]) == 0
    captured = capsys.readouterr()
    assert "usage: dca" in captured.out


def test_version_exits_zero(capsys) -> None:
    assert main(["--version"]) == 0
    assert "0.1.0" in capsys.readouterr().out


def test_run_requires_task(workspace: Path, capsys) -> None:
    assert main(["run", "--cwd", str(workspace)]) == 2
    assert "缺少任务文本" in capsys.readouterr().err


def test_task_and_task_file_are_mutually_exclusive(workspace: Path, tmp_path: Path) -> None:
    task_file = tmp_path / "task.md"
    task_file.write_text("do it", encoding="utf-8")
    code = main(["run", "inline", "--task-file", str(task_file), "--cwd", str(workspace)])
    assert code == 2


def test_missing_task_file(tmp_path: Path) -> None:
    assert main(["run", "--task-file", str(tmp_path / "nope.md"), "--cwd", str(tmp_path)]) == 2


def test_empty_task_file(tmp_path: Path) -> None:
    task_file = tmp_path / "task.md"
    task_file.write_text("", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    assert main(["run", "--task-file", str(task_file), "--cwd", str(workspace)]) == 2


def test_missing_model(workspace: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("DCA_MODEL", raising=False)
    assert main(["run", "do it", "--cwd", str(workspace)]) == 2
    assert "DCA_MODEL" in capsys.readouterr().err


def test_empty_model_env_is_missing(workspace: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DCA_MODEL", "")
    assert main(["run", "do it", "--cwd", str(workspace)]) == 2
    assert "DCA_MODEL" in capsys.readouterr().err


def test_empty_model_flag_is_missing(workspace: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("DCA_MODEL", raising=False)
    assert main(["run", "do it", "--cwd", str(workspace), "--model", ""]) == 2
    assert "DCA_MODEL" in capsys.readouterr().err


def test_invalid_security_level(workspace: Path) -> None:
    assert main(["run", "do it", "--cwd", str(workspace), "--security-level", "L0"]) == 2


def test_cwd_must_exist(tmp_path: Path) -> None:
    assert main(["run", "do it", "--cwd", str(tmp_path / "missing")]) == 2


def test_doctor_runs(workspace: Path, capsys) -> None:
    assert main(["doctor", "--cwd", str(workspace)]) == 0
    output = capsys.readouterr().out
    assert "[ok] deepagents" in output
    assert "安全等级: L1" in output
