from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from tests.support import AllowAll, ScriptedModel

from dca.errors import ChangeScopeError, DirtyWorkspaceError, PolicyDenied
from dca.services.workspace import WorkspaceService
from dca.session import SessionConfig, SessionStatus
from dca.workflow import (
    ChangeSetManager,
    CodeChangeWorkflow,
    DiffReviewer,
    RepairController,
    ReviewSeverity,
    RiskLevel,
    SessionAgentRunner,
    TaskPlan,
    TaskPlanner,
    VerificationCommand,
    VerificationResult,
    VerificationRunner,
    VerificationStatus,
    WorkflowOptions,
    WorkflowStage,
    WorkflowStatus,
)
from dca.workflow.models import ChangeSet, FileChange, PlannedChange


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _completed() -> object:
    from dca.session import SessionResult

    return SessionResult(
        session_id="s",
        status=SessionStatus.COMPLETED,
        exit_code=0,
        final_message="done",
        changes=(),
        tests=(),
        denials=0,
        steps=1,
        tool_calls=("edit_file",),
        audit_path=None,
        audit_degraded=False,
        model_label="fake",
    )


def _cancelled() -> object:
    from dca.session import SessionResult

    return SessionResult(
        session_id="s",
        status=SessionStatus.CANCELLED,
        exit_code=130,
        final_message="cancelled",
        changes=(),
        tests=(),
        denials=0,
        steps=1,
        tool_calls=(),
        audit_path=None,
        audit_degraded=False,
        model_label="fake",
    )


class RecordingRunner:
    def __init__(self, workspace: Path, values: list[str] | None = None) -> None:
        self.workspace = workspace
        self.values = values or ["first"]
        self.calls = 0

    def run(self, task: str, *, write_scope, feedback=()):
        del task, feedback
        write_scope.assert_write_allowed("hello.txt")
        path = self.workspace / "hello.txt"
        path.write_text(self.values[self.calls], encoding="utf-8")
        self.calls += 1
        return _completed()


def test_plan_contains_requirements_scope_and_verification(workspace: Path) -> None:
    (workspace / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    (workspace / "tests").mkdir()
    (workspace / "tests" / "test_a.py").write_text(
        "def test_a():\n    assert True\n", encoding="utf-8"
    )
    planner = TaskPlanner(WorkspaceService(workspace))
    before = (workspace / "hello.txt").read_text(encoding="utf-8")
    plan = planner.plan(
        "修改 hello 文件",
        allowed_files=("hello.txt",),
        budget_chars=3000,
        max_files=3,
    )
    after = (workspace / "hello.txt").read_text(encoding="utf-8")
    assert before == after
    assert plan.goal
    assert plan.constraints
    assert plan.allowed_files == ("hello.txt",)
    assert plan.verification_commands
    assert plan.changes[0].requirement == "修改 hello 文件"
    assert plan.changes[0].reason
    assert plan.changes[0].risk in {RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH}
    assert plan.read_only_phase is True


def test_plan_phase_does_not_modify_files(workspace: Path) -> None:
    planner = TaskPlanner(WorkspaceService(workspace))
    target = workspace / "src" / "a.py"
    before = target.read_bytes()
    planner.plan("inspect src", allowed_files=("src/a.py",), budget_chars=3000, max_files=3)
    assert target.read_bytes() == before


def test_change_scope_blocks_unplanned_file(workspace: Path) -> None:
    scope = ChangeSetManager(WorkspaceService(workspace), ("hello.txt",))
    with pytest.raises(ChangeScopeError):
        scope.assert_write_allowed("src/a.py")
    assert _read(workspace / "src" / "a.py") == "def main():\n    return 1\n"


def test_change_scope_rejects_outside_and_symlink(workspace: Path, outside: Path) -> None:
    workspace_service = WorkspaceService(workspace)
    with pytest.raises(PolicyDenied):
        ChangeSetManager(workspace_service, ("../outside/secret.txt",))
    link = workspace / "escape"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            pytest.skip("环境不允许创建符号链接或 junction")
    try:
        with pytest.raises(PolicyDenied):
            ChangeSetManager(workspace_service, ("escape/secret.txt",))
    finally:
        link.unlink(missing_ok=True)


def test_real_git_dirty_target_is_detected(workspace: Path) -> None:
    if subprocess.run(["git", "--version"], capture_output=True, check=False).returncode != 0:
        pytest.skip("git not installed")
    commands = [
        ["git", "init"],
        ["git", "add", "."],
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "baseline",
        ],
    ]
    for argv in commands:
        result = subprocess.run(argv, cwd=workspace, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            pytest.skip(f"git setup failed: {result.stderr[-200:]}")
    (workspace / "hello.txt").write_text("user changed\n", encoding="utf-8")
    scope = ChangeSetManager(WorkspaceService(workspace), ("hello.txt",))
    assert scope.dirty_allowed == ("hello.txt",)


def test_dirty_target_is_not_overwritten(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = workspace / "hello.txt"
    original = _read(target)
    monkeypatch.setattr(
        ChangeSetManager,
        "_git_status",
        lambda _self: " M hello.txt\n",
    )
    scope = ChangeSetManager(WorkspaceService(workspace), ("hello.txt",))
    assert scope.dirty_allowed == ("hello.txt",)
    with pytest.raises(DirtyWorkspaceError):
        scope.assert_write_allowed("hello.txt")
    assert _read(target) == original


def test_diff_reviewer_detects_unplanned_change() -> None:
    change = FileChange(
        path="src/unplanned.py",
        before_sha256="a",
        after_sha256="b",
        diff="--- a/src/unplanned.py\n+++ b/src/unplanned.py\n@@ -1 +1 @@\n-x\n+y\n",
        added_lines=1,
        removed_lines=1,
        created=False,
        deleted=False,
        allowed=True,
        planned=False,
    )
    changes = ChangeSet(
        changes=(change,),
        unplanned=(),
        dirty_paths=(),
        allowed_files=("src/planned.py",),
        git_status_before="",
        git_status_after="",
        baseline_at="",
        scope_ok=True,
    )
    plan = TaskPlan(
        task="t",
        goal="g",
        constraints=(),
        changes=(PlannedChange(path="src/planned.py", reason="r", requirement="t"),),
        evidence=(),
        verification_commands=(),
        approvals_required=(),
        risks=(),
    )
    result = DiffReviewer().review(changes, plan)
    assert result.blocking is True
    assert any(finding.rule == "unplanned_change" for finding in result.findings)
    assert any(finding.severity is ReviewSeverity.HIGH for finding in result.findings)


def test_diff_reviewer_reports_real_added_line_for_secret() -> None:
    change = FileChange(
        path="src/a.py",
        before_sha256="a",
        after_sha256="b",
        diff="--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1,2 @@\n x\n+API_KEY=1234567890abcdef\n",
        added_lines=1,
        removed_lines=0,
        created=False,
        deleted=False,
        allowed=True,
        planned=True,
    )
    plan = TaskPlan(
        task="t",
        goal="g",
        constraints=(),
        changes=(PlannedChange(path="src/a.py", reason="r", requirement="t"),),
        evidence=(),
        verification_commands=(),
        approvals_required=(),
        risks=(),
    )
    result = DiffReviewer().review(
        ChangeSet(
            changes=(change,),
            unplanned=(),
            dirty_paths=(),
            allowed_files=("src/a.py",),
            git_status_before="",
            git_status_after="",
            baseline_at="",
            scope_ok=True,
        ),
        plan,
    )
    secret = next(finding for finding in result.findings if finding.rule == "possible_secret")
    assert secret.line == 2
    assert result.blocking is True


def test_verification_runner_keeps_real_failure(workspace: Path) -> None:
    command = VerificationCommand(
        name="fail",
        argv=(sys.executable, "-c", "import sys; print('bad', file=sys.stderr); sys.exit(7)"),
        timeout_s=30,
        required=True,
        reason="test",
    )
    result = VerificationRunner(WorkspaceService(workspace)).run((command,))
    assert len(result) == 1
    assert result[0].status is VerificationStatus.FAILED
    assert result[0].exit_code == 7
    assert "bad" in result[0].stderr_summary
    assert result[0].duration_ms >= 0


def test_verification_timeout_is_recorded(workspace: Path) -> None:
    command = VerificationCommand(
        name="timeout",
        argv=(sys.executable, "-c", "import time; time.sleep(2)"),
        timeout_s=0.1,
        required=True,
        reason="test",
    )
    result = VerificationRunner(WorkspaceService(workspace)).run((command,))
    assert result[0].status is VerificationStatus.FAILED
    assert result[0].timed_out is True


def test_repair_controller_respects_max_attempts() -> None:
    counter = {"n": 0}

    def verify() -> tuple[VerificationResult, ...]:
        counter["n"] += 1
        return (
            VerificationResult(
                name="t",
                argv=("x",),
                status=VerificationStatus.FAILED,
                exit_code=1,
                stdout_summary="",
                stderr_summary="same",
                duration_ms=0,
                reason=f"reason-{counter['n']}",
            ),
        )

    initial = verify()
    run = RepairController(3).run(
        initial,
        lambda _attempt, _errors: ("src/a.py",),
        verify,
    )
    assert len(run.attempts) == 3
    assert run.success is False
    assert run.stopped_reason == "max_attempts"


def test_repair_controller_stops_when_no_progress() -> None:
    failed = VerificationResult(
        name="t",
        argv=("x",),
        status=VerificationStatus.FAILED,
        exit_code=1,
        stdout_summary="",
        stderr_summary="same",
        duration_ms=0,
        reason="same",
    )
    run = RepairController(3).run(
        (failed,), lambda _attempt, _errors: ("src/a.py",), lambda: (failed,)
    )
    assert run.success is False
    assert run.stopped_reason == "no_progress"
    assert len(run.attempts) == 1


def test_repair_controller_stops_when_no_change() -> None:
    failed = VerificationResult(
        name="t",
        argv=("x",),
        status=VerificationStatus.FAILED,
        exit_code=1,
        stdout_summary="",
        stderr_summary="same",
        duration_ms=0,
        reason="exit",
    )
    run = RepairController(3).run((failed,), lambda _attempt, _errors: (), lambda: (failed,))
    assert run.success is False
    assert run.stopped_reason == "no_changes"
    assert len(run.attempts) == 1


def test_high_risk_requires_approval(workspace: Path) -> None:
    class NeverRunner:
        calls = 0

        def run(self, *args, **kwargs):
            self.calls += 1
            raise AssertionError("must not run")

    runner = NeverRunner()
    workflow = CodeChangeWorkflow(WorkspaceService(workspace), runner)  # type: ignore[arg-type]
    plan = workflow.planner.plan("security permission change", allowed_files=("hello.txt",))
    assert any(change.risk is RiskLevel.HIGH for change in plan.changes)
    report = workflow.run(
        "security permission change",
        WorkflowOptions(allowed_files=("hello.txt",), max_repairs=0),
    )
    assert report.status is WorkflowStatus.NEEDS_APPROVAL
    assert report.passed is False
    assert runner.calls == 0


def test_workflow_does_not_mark_unexecuted_verification_as_passed(workspace: Path) -> None:
    runner = RecordingRunner(workspace, ["hello\nworkflow\n"])
    workflow = CodeChangeWorkflow(WorkspaceService(workspace), runner)
    command = VerificationCommand(
        name="not-run",
        argv=(sys.executable, "-c", "print('must not execute')"),
        timeout_s=30,
        required=True,
        reason="test",
        approved=False,
    )
    report = workflow.run(
        "modify hello",
        WorkflowOptions(
            allowed_files=("hello.txt",),
            verification_commands=(command,),
            max_repairs=0,
        ),
    )
    assert report.status is WorkflowStatus.FAILED
    assert report.passed is False
    assert report.verification[0].status is VerificationStatus.NOT_RUN
    assert any("verification:not-run" in item for item in report.unexecuted)


def test_workflow_repair_loop_uses_real_verification(workspace: Path) -> None:
    runner = RecordingRunner(workspace, ["hello\nfirst\n", "hello\nsecond\n"])
    workflow = CodeChangeWorkflow(WorkspaceService(workspace), runner)
    command = VerificationCommand(
        name="check",
        argv=(sys.executable, "-c", "print('check')"),
        timeout_s=30,
        required=True,
        reason="test",
    )
    calls = {"count": 0}

    def executor(command: VerificationCommand) -> VerificationResult:
        del command
        calls["count"] += 1
        failed = calls["count"] == 1
        return VerificationResult(
            name="check",
            argv=(sys.executable, "-c", "print('check')"),
            status=VerificationStatus.FAILED if failed else VerificationStatus.PASSED,
            exit_code=1 if failed else 0,
            stdout_summary="",
            stderr_summary="check failed" if failed else "",
            duration_ms=1,
            reason="exit_code=1" if failed else "",
        )

    workflow.verifier = VerificationRunner(WorkspaceService(workspace), executor=executor)
    report = workflow.run(
        "modify hello",
        WorkflowOptions(
            allowed_files=("hello.txt",),
            verification_commands=(command,),
            max_repairs=1,
        ),
    )
    assert report.passed is True
    assert report.repair_run is not None
    assert len(report.repair_run.attempts) == 1
    assert runner.calls == 2


def test_workflow_tool_scope_blocks_outside_file(workspace: Path) -> None:
    target = workspace / "src" / "a.py"
    before = target.read_text(encoding="utf-8")
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {
                            "path": "src/a.py",
                            "mode": "replace",
                            "old_string": "return 1",
                            "new_string": "return 2",
                        },
                        "id": "c1",
                    }
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    base = SessionConfig(
        task="dummy",
        workspace_root=workspace,
        model=model,
        interactive=True,
        approval_handler=AllowAll(),
        session_timeout_s=60,
    )
    workflow = CodeChangeWorkflow(WorkspaceService(workspace), SessionAgentRunner(base))
    report = workflow.run(
        "modify hello",
        WorkflowOptions(allowed_files=("hello.txt",), max_repairs=0),
    )
    assert target.read_text(encoding="utf-8") == before
    assert report.status is WorkflowStatus.FAILED


def test_failed_agent_never_reports_success(workspace: Path) -> None:
    class FailedRunner:
        def run(self, *args, **kwargs):
            from dca.session import SessionResult

            return SessionResult(
                session_id="s",
                status=SessionStatus.FAILED,
                exit_code=4,
                final_message="",
                changes=(),
                tests=(),
                denials=0,
                steps=0,
                tool_calls=(),
                audit_path=None,
                audit_degraded=False,
                model_label="fake",
            )

    workflow = CodeChangeWorkflow(WorkspaceService(workspace), FailedRunner())  # type: ignore[arg-type]
    report = workflow.run(
        "modify hello",
        WorkflowOptions(allowed_files=("hello.txt",), max_repairs=0),
    )
    assert report.status is WorkflowStatus.FAILED
    assert report.passed is False


def test_cancelled_agent_reports_cancelled_and_progress(workspace: Path) -> None:
    class CancelledRunner:
        def run(self, *args, **kwargs):
            return _cancelled()

    stages: list[WorkflowStage] = []
    workflow = CodeChangeWorkflow(
        WorkspaceService(workspace),
        CancelledRunner(),  # type: ignore[arg-type]
        progress=lambda event: stages.append(event.stage),
    )
    report = workflow.run(
        "modify hello",
        WorkflowOptions(allowed_files=("hello.txt",), max_repairs=0),
    )
    assert report.status is WorkflowStatus.CANCELLED
    assert report.passed is False
    assert WorkflowStage.PLANNING in stages
    assert WorkflowStage.CANCELLED in stages
