"""Real verification execution and project command discovery."""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence

from dca.errors import DcaError
from dca.services.workspace import WorkspaceService
from dca.tools.process import run_verification_argv
from dca.workflow.models import (
    VerificationCommand,
    VerificationResult,
    VerificationStatus,
)

MAX_COMMANDS = 10
MAX_TIMEOUT_S = 1800.0


def discover_verification_commands(
    workspace: WorkspaceService,
) -> tuple[VerificationCommand, ...]:
    """Return conservative commands that the project actually supports.

    Only the Python/pytest convention is auto-discovered.  Other ecosystems need
    an explicit ``--verify-command`` so the workflow does not invent ``npm test``
    or a build command that the project never declared.
    """

    root = workspace.root
    tests = root / "tests"
    has_python_project = (root / "pyproject.toml").is_file() or (root / "setup.py").is_file()
    if not (has_python_project and tests.is_dir()):
        return ()
    return (
        VerificationCommand(
            name="pytest",
            argv=(sys.executable, "-m", "pytest", "-q"),
            timeout_s=600.0,
            required=True,
            reason="pyproject/setup + tests directory present",
            approved=True,
        ),
    )


class VerificationRunner:
    def __init__(
        self,
        workspace: WorkspaceService,
        *,
        executor: Callable[[VerificationCommand], VerificationResult] | None = None,
    ) -> None:
        self.workspace = workspace
        self._executor = executor

    def run(
        self,
        commands: Sequence[VerificationCommand],
        *,
        allowed_argv: set[tuple[str, ...]] | None = None,
    ) -> tuple[VerificationResult, ...]:
        results: list[VerificationResult] = []
        for command in list(commands)[:MAX_COMMANDS]:
            if not command.approved:
                results.append(self._not_run(command, "command_not_approved"))
                continue
            if allowed_argv is not None and command.argv not in allowed_argv:
                results.append(self._not_run(command, "command_not_allowlisted"))
                continue
            if not command.argv:
                results.append(self._not_run(command, "empty_argv"))
                continue
            if command.timeout_s <= 0 or command.timeout_s > MAX_TIMEOUT_S:
                results.append(self._not_run(command, "invalid_timeout"))
                continue
            if self._executor is not None:
                try:
                    results.append(self._executor(command))
                except Exception as exc:  # noqa: BLE001 - actual failures must be recorded
                    results.append(
                        VerificationResult(
                            name=command.name,
                            argv=command.argv,
                            status=VerificationStatus.NOT_RUN,
                            exit_code=None,
                            stdout_summary="",
                            stderr_summary=str(exc)[:2000],
                            duration_ms=0,
                            reason=f"executor_error:{type(exc).__name__}",
                            required=command.required,
                        )
                    )
                continue
            try:
                result = run_verification_argv(
                    self.workspace,
                    command.argv,
                    timeout_s=command.timeout_s,
                )
            except DcaError as exc:
                results.append(
                    VerificationResult(
                        name=command.name,
                        argv=command.argv,
                        status=VerificationStatus.NOT_RUN,
                        exit_code=None,
                        stdout_summary="",
                        stderr_summary=exc.message[:2000],
                        duration_ms=0,
                        reason=f"execution_error:{exc.error_type}",
                        required=command.required,
                    )
                )
                continue
            status = (
                VerificationStatus.PASSED
                if result.exit_code == 0 and not result.timed_out and not result.cancelled
                else VerificationStatus.FAILED
            )
            reason = ""
            if result.timed_out:
                reason = "timed_out"
            elif result.cancelled:
                reason = "cancelled"
            elif result.exit_code != 0:
                reason = f"exit_code={result.exit_code}"
            results.append(
                VerificationResult(
                    name=command.name,
                    argv=command.argv,
                    status=status,
                    exit_code=result.exit_code,
                    stdout_summary=_summary(result.stdout),
                    stderr_summary=_summary(result.stderr),
                    duration_ms=result.duration_ms,
                    reason=reason,
                    timed_out=result.timed_out,
                    cancelled=result.cancelled,
                    required=command.required,
                )
            )
        return tuple(results)

    @staticmethod
    def _not_run(command: VerificationCommand, reason: str) -> VerificationResult:
        return VerificationResult(
            name=command.name,
            argv=command.argv,
            status=VerificationStatus.NOT_RUN,
            exit_code=None,
            stdout_summary="",
            stderr_summary="",
            duration_ms=0,
            reason=reason,
            required=command.required,
        )


def commands_from_argv(values: Sequence[str]) -> tuple[VerificationCommand, ...]:
    """Parse explicit CLI command lines without a shell.

    This is deliberately a small shlex split (no expansion, no shell).  The
    resulting argv is shown in the report before execution.
    """

    import shlex

    commands: list[VerificationCommand] = []
    for index, value in enumerate(values, start=1):
        argv = tuple(shlex.split(value, posix=False))
        if not argv:
            raise ValueError("验证命令不能为空")
        commands.append(
            VerificationCommand(
                name=f"cli-{index}",
                argv=argv,
                timeout_s=600.0,
                required=True,
                reason="explicit --verify-command",
                approved=True,
            )
        )
    return tuple(commands)


def _summary(text: str) -> str:
    value = text.strip()
    if len(value) <= 3000:
        return value
    return value[:1500] + "\n...[truncated]...\n" + value[-1500:]
