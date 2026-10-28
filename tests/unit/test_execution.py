from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

from dca.config import SECURITY_BANNER
from dca.services.execution import CancelToken, CommandSpec, ExecutionService


def _python(code: str) -> tuple[str, str]:
    return (sys.executable, "-c", code)


def test_normal_command(workspace: Path) -> None:
    service = ExecutionService(workspace)
    result = service.run(CommandSpec(argv=_python("print('hi')"), cwd=workspace, timeout_s=10))
    assert result.status == "ok"
    assert result.exit_code == 0
    assert "hi" in result.stdout


def test_nonzero_exit_is_a_normal_result(workspace: Path) -> None:
    service = ExecutionService(workspace)
    result = service.run(
        CommandSpec(argv=_python("raise SystemExit(3)"), cwd=workspace, timeout_s=10)
    )
    assert result.status == "ok"
    assert result.exit_code == 3


def test_timeout_kills_process_and_reports_124(workspace: Path) -> None:
    heartbeat = workspace / "heartbeat.txt"
    script = workspace / "loop.py"
    script.write_text(
        "import pathlib, sys, time\n"
        "p = pathlib.Path(sys.argv[1])\n"
        "while True:\n"
        "    p.write_text(str(time.time()), encoding='utf-8')\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    service = ExecutionService(workspace)
    started = time.monotonic()
    result = service.run(
        CommandSpec(
            argv=(sys.executable, str(script), str(heartbeat)), cwd=workspace, timeout_s=0.5
        )
    )
    elapsed = time.monotonic() - started
    assert result.timed_out is True
    assert result.exit_code == 124
    assert elapsed < 5
    deadline = time.monotonic() + 2
    while not heartbeat.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert heartbeat.exists()
    frozen = heartbeat.read_text(encoding="utf-8")
    time.sleep(0.6)
    assert heartbeat.read_text(encoding="utf-8") == frozen


def test_cancel_kills_process_and_reports_cancelled(workspace: Path) -> None:
    heartbeat = workspace / "cancel-heartbeat.txt"
    script = workspace / "loop_cancel.py"
    script.write_text(
        "import pathlib, sys, time\n"
        "p = pathlib.Path(sys.argv[1])\n"
        "while True:\n"
        "    p.write_text(str(time.time()), encoding='utf-8')\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    service = ExecutionService(workspace)
    token = CancelToken()
    results = []
    thread = threading.Thread(
        target=lambda: results.append(
            service.run(
                CommandSpec(
                    argv=(sys.executable, str(script), str(heartbeat)),
                    cwd=workspace,
                    timeout_s=10,
                ),
                token,
            )
        ),
        daemon=True,
    )
    thread.start()
    deadline = time.monotonic() + 3
    while not heartbeat.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    token.cancel("user")
    thread.join(timeout=5)
    assert results
    result = results[0]
    assert result.cancelled is True
    assert result.exit_code == 130
    frozen = heartbeat.read_text(encoding="utf-8")
    time.sleep(0.4)
    assert heartbeat.read_text(encoding="utf-8") == frozen


def test_cwd_outside_workspace_is_rejected_without_spawning(workspace: Path, outside: Path) -> None:
    marker = outside / "should-not-exist.txt"
    service = ExecutionService(workspace)
    result = service.run(
        CommandSpec(
            argv=_python(f"from pathlib import Path; Path({str(marker)!r}).write_text('x')"),
            cwd=outside,
            timeout_s=10,
        )
    )
    assert result.status == "error"
    assert result.error_type == "policy_denied"
    assert not marker.exists()


def test_environment_allowlist_does_not_leak(workspace: Path, monkeypatch) -> None:
    monkeypatch.setenv("DCA_TEST_SECRET", "leak-me")
    service = ExecutionService(workspace)
    result = service.run(
        CommandSpec(
            argv=_python(
                "import os; print(os.environ.get('DCA_TEST_SECRET', '<missing>')); "
                "print(bool(os.environ.get('PATH')))"
            ),
            cwd=workspace,
            timeout_s=10,
        )
    )
    assert "<missing>" in result.stdout
    assert "leak-me" not in result.stdout
    assert "True" in result.stdout


def test_spawn_error(workspace: Path) -> None:
    service = ExecutionService(workspace)
    result = service.run(
        CommandSpec(argv=("definitely-not-a-real-executable-xyz",), cwd=workspace, timeout_s=10)
    )
    assert result.status == "error"
    assert result.error_type == "spawn_error"


def test_output_truncation(workspace: Path) -> None:
    service = ExecutionService(workspace)
    result = service.run(
        CommandSpec(argv=_python("print('x' * 300000)"), cwd=workspace, timeout_s=20)
    )
    assert result.truncated is True
    assert len(result.stdout.encode("utf-8")) <= 256 * 1024


def test_shell_is_not_an_os_sandbox(outside: Path, workspace: Path) -> None:
    """L1 is approval-only: an approved child can write outside the workspace.

    This is a boundary test of the honest security claim, not a test that the
    operation should fail.  If an OS sandbox is added later, this test must
    change to assert denial.
    """

    marker = outside / "written-by-child.txt"
    service = ExecutionService(workspace)
    result = service.run(
        CommandSpec(
            argv=_python(f"from pathlib import Path; Path({str(marker)!r}).write_text('x')"),
            cwd=workspace,
            timeout_s=10,
        )
    )
    assert result.exit_code == 0
    assert marker.exists()
    assert "未启用" in SECURITY_BANNER
    assert "操作系统级文件隔离" in SECURITY_BANNER


def test_requires_isolation_fails_closed(workspace: Path) -> None:
    marker = workspace / "isolation-marker.txt"
    result = ExecutionService(workspace).run(
        CommandSpec(
            argv=_python(f"from pathlib import Path; Path({str(marker)!r}).write_text('x')"),
            cwd=workspace,
            timeout_s=10,
            requires_isolation=True,
        )
    )
    assert result.status == "error"
    assert result.error_type == "isolation_unavailable"
    assert result.exit_code is None
    assert not marker.exists()
