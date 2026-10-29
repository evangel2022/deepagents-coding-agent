from __future__ import annotations

import sys
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from tests.support import AllowAll, ScriptedModel

from dca.errors import UsageError, WorkspaceError
from dca.services.execution import CommandSpec, ExecutionService
from dca.services.workspace import WorkspaceService
from dca.session import SessionService
from dca.tools.codebase import CodebaseService
from dca.tui.controller import TuiController
from dca.workflow.planner import TaskPlanner
from dca.workspace_state import (
    WorkspaceConfigStore,
    WorkspaceManager,
    default_workspace_state_path,
)


def _projects(tmp_path: Path) -> tuple[Path, Path]:
    a = tmp_path / "Project A 中文"
    b = tmp_path / "Project B with spaces"
    a.mkdir()
    b.mkdir()
    (a / "a.txt").write_text("PROJECT_A\n", encoding="utf-8")
    (b / "b.txt").write_text("PROJECT_B\n", encoding="utf-8")
    return a, b


def _controller(root: Path, state_path: Path) -> TuiController:
    manager = WorkspaceManager(WorkspaceService(root), state_path=state_path)
    return TuiController(
        WorkspaceService(root),
        ScriptedModel(responses=[AIMessage(content="ok")]),
        max_repairs=0,
        workspace_manager=manager,
    )


def test_switch_valid_directory_and_persist_recent(tmp_path: Path) -> None:
    a, b = _projects(tmp_path)
    state_path = tmp_path / "state" / "workspaces.json"
    controller = _controller(a, state_path)
    selected = controller.switch_workspace(str(b))
    assert selected == str(b.resolve())
    assert controller.workspace.root == b.resolve()
    assert (
        "PROJECT_B" in controller.workspace.read_text(controller.workspace.resolve("b.txt")).content
    )
    assert (a / "a.txt").read_text(encoding="utf-8") == "PROJECT_A\n"
    config = WorkspaceConfigStore(state_path).load()
    assert config.default_workspace == str(b.resolve())
    assert str(a.resolve()) in config.recent
    assert str(b.resolve()) in config.recent
    assert WorkspaceConfigStore(default_workspace_state_path(b)).load().default_workspace == str(
        b.resolve()
    )


def test_missing_directory_rejected_and_create_is_explicit(tmp_path: Path) -> None:
    a, _ = _projects(tmp_path)
    controller = _controller(a, tmp_path / "state.json")
    target = tmp_path / "new project"
    with pytest.raises(WorkspaceError) as exc:
        controller.switch_workspace(str(target))
    assert exc.value.error_type == "workspace_not_found"
    assert controller.workspace.root == a.resolve()
    selected = controller.switch_workspace(str(target), create=True)
    assert selected == str(target.resolve())
    assert target.is_dir()
    assert controller.workspace.root == target.resolve()


def test_switch_cancel_and_busy_do_not_change_workspace(tmp_path: Path) -> None:
    a, b = _projects(tmp_path)
    controller = _controller(a, tmp_path / "state.json")
    controller._busy = True
    with pytest.raises(UsageError):
        controller.switch_workspace(str(b))
    assert controller.workspace.root == a.resolve()
    controller._busy = False
    assert controller.switch_workspace(str(b)) == str(b.resolve())
    controller._busy = True
    with pytest.raises(UsageError):
        controller.switch_workspace(str(a))
    assert controller.workspace.root == b.resolve()


def test_switch_save_failure_keeps_old_workspace(tmp_path: Path) -> None:
    a, b = _projects(tmp_path)
    manager = WorkspaceManager(WorkspaceService(a), state_path=tmp_path / "state.json")
    controller = TuiController(
        WorkspaceService(a),
        ScriptedModel(responses=[AIMessage(content="ok")]),
        max_repairs=0,
        workspace_manager=manager,
    )

    def fail_save(config: object) -> None:
        del config
        raise WorkspaceError("disk full", error_type="workspace_config_write_failed")

    manager.store.save = fail_save  # type: ignore[method-assign]
    with pytest.raises(WorkspaceError):
        controller.switch_workspace(str(b))
    assert controller.workspace.root == a.resolve()
    assert (a / "a.txt").exists()


def test_workspace_config_corruption_is_explicit(tmp_path: Path) -> None:
    path = tmp_path / "workspaces.json"
    path.write_text("{bad", encoding="utf-8")
    with pytest.raises(WorkspaceError) as exc:
        WorkspaceConfigStore(path).load()
    assert exc.value.error_type == "workspace_config_corrupt"


def test_workspace_probe_checks_write_permission(tmp_path: Path) -> None:
    a, _ = _projects(tmp_path)
    manager = WorkspaceManager(WorkspaceService(a), state_path=tmp_path / "state.json")
    original = Path.write_text
    probe_name = ".dca-workspace-probe-"

    def deny_probe(self: Path, *args: object, **kwargs: object) -> int:
        if self.name.startswith(probe_name):
            raise PermissionError("simulated write denial")
        return original(self, *args, **kwargs)

    Path.write_text = deny_probe  # type: ignore[method-assign]
    try:
        with pytest.raises(WorkspaceError) as exc:
            manager.validate_candidate(str(a))
        assert exc.value.error_type == "workspace_not_writable"
        assert "受限沙箱" in str(exc.value)
    finally:
        Path.write_text = original  # type: ignore[method-assign]


def test_agent_write_after_switch_uses_new_workspace(tmp_path: Path) -> None:
    a, b = _projects(tmp_path)
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {"path": "new.txt", "mode": "create", "new_string": "NEW\n"},
                        "id": "c1",
                    }
                ],
            ),
            AIMessage(content="created"),
        ]
    )
    controller = TuiController(
        WorkspaceService(a),
        model,
        max_repairs=0,
        workspace_manager=WorkspaceManager(WorkspaceService(a), state_path=tmp_path / "state.json"),
    )
    controller.set_approval_handler(AllowAll())
    controller.switch_workspace(str(b))
    controller.allowed_files = ("new.txt",)
    report = controller.run_task("create new.txt")
    assert (b / "new.txt").read_text(encoding="utf-8") == "NEW\n"
    assert not (a / "new.txt").exists()
    assert any(change.path == "new.txt" for change in report.changes.changes)
    found = CodebaseService(controller.workspace).search_code("NEW")
    assert any(item.path == "new.txt" for item in found.hits)


def test_empty_project_infers_binary_search_file(tmp_path: Path) -> None:
    empty = tmp_path / "empty project"
    empty.mkdir()
    plan = TaskPlanner(WorkspaceService(empty)).plan("写个简单的二分查找")
    assert [change.path for change in plan.changes] == ["binary_search.py"]
    assert not (empty / "binary_search.py").exists()


def test_empty_project_does_not_infer_when_user_says_no_file(tmp_path: Path) -> None:
    empty = tmp_path / "empty project"
    empty.mkdir()
    with pytest.raises(WorkspaceError) as exc:
        TaskPlanner(WorkspaceService(empty)).plan("写个简单的二分查找 不用生成文件")
    assert exc.value.error_type == "empty_plan"
    assert "/allow" in str(exc.value)


def test_empty_project_does_not_infer_for_read_only_question(tmp_path: Path) -> None:
    empty = tmp_path / "empty project"
    empty.mkdir()
    with pytest.raises(WorkspaceError) as exc:
        TaskPlanner(WorkspaceService(empty)).plan("解释一下二分查找")
    assert exc.value.error_type == "empty_plan"


def test_empty_project_agent_creates_inferred_file(tmp_path: Path) -> None:
    empty = tmp_path / "empty project"
    empty.mkdir()
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {
                            "path": "binary_search.py",
                            "mode": "create",
                            "new_string": "def binary_search(values, target):\n    return -1\n",
                        },
                        "id": "c1",
                    }
                ],
            ),
            AIMessage(content="created"),
        ]
    )
    controller = TuiController(
        WorkspaceService(empty),
        model,
        max_repairs=0,
        workspace_manager=WorkspaceManager(
            WorkspaceService(empty), state_path=tmp_path / "state.json"
        ),
    )
    controller.set_approval_handler(AllowAll())
    controller.run_task("写个简单的二分查找")
    assert (empty / "binary_search.py").exists()
    assert "def binary_search" in (empty / "binary_search.py").read_text(encoding="utf-8")


def test_read_write_after_switch_uses_new_root(tmp_path: Path) -> None:
    a, b = _projects(tmp_path)
    controller = _controller(a, tmp_path / "state.json")
    controller.switch_workspace(str(b))
    b_path = controller.workspace.resolve("b.txt")
    assert "PROJECT_B" in controller.workspace.read_text(b_path).content
    created = controller.workspace.write_text(
        controller.workspace.resolve("created.txt"), mode="create", new_string="new\n"
    )
    assert created.created is True
    assert (b / "created.txt").read_text(encoding="utf-8") == "new\n"
    assert not (a / "created.txt").exists()


def test_shell_cwd_is_new_workspace(tmp_path: Path) -> None:
    _, b = _projects(tmp_path)
    service = ExecutionService(b)
    result = service.run(
        CommandSpec(
            argv=(
                sys.executable,
                "-c",
                "from pathlib import Path; Path('cwd.txt').write_text('ok')",
            ),
            cwd=service.root,
            timeout_s=30,
        )
    )
    assert result.exit_code == 0
    assert (b / "cwd.txt").read_text(encoding="utf-8") == "ok"


def test_session_service_restores_recorded_workspace(tmp_path: Path) -> None:
    a, b = _projects(tmp_path)
    service = SessionService(a)
    session = service.create_session(model_label="test")
    loaded = service.load_session(session.session_id)
    assert loaded.workspace.root == a.resolve()
    # A service for Project B cannot use A's SessionStore; the recorded
    # workspace remains the source of truth for A's session.
    assert (b / "b.txt").exists()


def test_default_state_path_is_workspace_local(tmp_path: Path) -> None:
    a, _ = _projects(tmp_path)
    assert default_workspace_state_path(a) == a.resolve() / ".dca" / "workspaces.json"
