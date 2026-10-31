from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from tests.support import AllowAll, ScriptedModel

from dca.multiagent.executor import SessionSubTaskExecutor
from dca.multiagent.models import AgentRole, SubTask, SubTaskStatus
from dca.multiagent.resources import ResourceManager
from dca.multiagent.store import TaskStore
from dca.multiagent.worktree import (
    WorktreeBaselineError,
    WorktreeConflictError,
    WorktreeDirtyError,
    WorktreeError,
    WorktreeGitError,
    WorktreeManager,
    WorktreePathError,
    WorktreeStatus,
    WorktreeTimeout,
)
from dca.services.workspace import WorkspaceService


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "DCA Test")
    _git(repo, "config", "user.email", "dca@example.invalid")
    (repo / "shared.py").write_text("base\n", encoding="utf-8")
    (repo / "marker.txt").write_text("marker\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".dca/\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    (repo / ".dca").mkdir()
    return repo


def _manager(repo: Path, *, required: tuple[str, ...] = ()) -> WorktreeManager:
    store = TaskStore(repo / ".dca")
    return WorktreeManager(repo, store, baseline_required_paths=required)


def _plan(manager: WorktreeManager, repo: Path) -> str:
    return manager.store.create_plan("worktree test", repo).plan_id


def test_create_worktree_and_verify_branch(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    manager = _manager(repo, required=("marker.txt",))
    plan = _plan(manager, repo)
    profile = manager.create_worktree(plan, "coding-1", "coding")
    assert profile.status is WorktreeStatus.ACTIVE
    assert Path(profile.workspace_path).is_dir()
    assert profile.branch_name == "dca/task/coding-1"
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 2
    assert manager.validate_worktree(profile)
    assert manager.get_worktree("coding-1") == profile


def test_two_tasks_same_file_do_not_overwrite(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    manager = _manager(repo)
    plan = _plan(manager, repo)
    a = manager.create_worktree(plan, "coding-a", "coding")
    b = manager.create_worktree(plan, "coding-b", "coding")
    assert a.workspace_path != b.workspace_path
    Path(a.workspace_path, "shared.py").write_text("A\n", encoding="utf-8")
    Path(b.workspace_path, "shared.py").write_text("B\n", encoding="utf-8")
    assert Path(a.workspace_path, "shared.py").read_text(encoding="utf-8") == "A\n"
    assert Path(b.workspace_path, "shared.py").read_text(encoding="utf-8") == "B\n"
    assert (repo / "shared.py").read_text(encoding="utf-8") == "base\n"


def test_same_task_reuses_existing_worktree(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    manager = _manager(repo)
    plan = _plan(manager, repo)
    first = manager.create_worktree(plan, "coding-1", "coding")
    second = manager.create_worktree(plan, "coding-1", "coding")
    assert first.worktree_id == second.worktree_id
    assert len(manager.list_worktrees(plan)) == 1
    assert manager.get_worktree_status("coding-1").exists


def test_directory_and_branch_conflicts_are_rejected(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    manager = _manager(repo)
    plan = _plan(manager, repo)
    path = repo / ".dca" / "worktrees" / "coding-1"
    path.mkdir(parents=True)
    with pytest.raises(WorktreeConflictError):
        manager.create_worktree(plan, "coding-1", "coding")
    shutil.rmtree(path)
    _git(repo, "branch", "dca/task/coding-1")
    with pytest.raises(WorktreeConflictError):
        manager.create_worktree(plan, "coding-1", "coding")


def test_invalid_commit_and_missing_baseline_are_rejected(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    manager = _manager(repo)
    plan = _plan(manager, repo)
    with pytest.raises((WorktreeBaselineError, WorktreeGitError)):
        manager.create_worktree(plan, "coding-1", "coding", base_commit="deadbeef")
    required = _manager(repo, required=("missing-on-purpose.py",))
    with pytest.raises(WorktreeBaselineError):
        required.create_worktree(plan, "coding-2", "coding")


def test_invalid_task_id_and_path_escape_are_rejected(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    manager = _manager(repo)
    plan = _plan(manager, repo)
    with pytest.raises(WorktreePathError):
        manager.create_worktree(plan, "../escape", "coding")
    with pytest.raises(WorktreePathError):
        manager.create_worktree(plan, "a/b", "coding")


def test_git_failure_is_distinct_from_business_state(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    store = TaskStore(repo / ".dca")
    manager = WorktreeManager(repo, store, git="git-does-not-exist")
    plan = store.create_plan("git failure", repo).plan_id
    with pytest.raises(WorktreeGitError):
        manager.create_worktree(plan, "coding-1", "coding")


def test_git_timeout_is_reported(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    store = TaskStore(repo / ".dca")
    manager = WorktreeManager(repo, store, timeout_s=0.0001)
    plan = store.create_plan("timeout", repo).plan_id
    with pytest.raises(WorktreeTimeout):
        manager.create_worktree(plan, "coding-1", "coding")


def test_persistence_and_recovery_discover_existing_worktree(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    manager = _manager(repo)
    plan = _plan(manager, repo)
    created = manager.create_worktree(plan, "coding-1", "coding")
    reopened = TaskStore(repo / ".dca")
    assert reopened.get_worktree("coding-1") is not None
    restarted = WorktreeManager(repo, reopened)
    again = restarted.create_worktree(plan, "coding-1", "coding")
    assert again.workspace_path == created.workspace_path
    assert len(restarted.list_worktrees(plan)) == 1


def test_orphan_detection_marks_without_deleting(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    manager = _manager(repo)
    plan = _plan(manager, repo)
    profile = manager.create_worktree(plan, "coding-1", "coding")
    shutil.rmtree(profile.workspace_path)
    orphaned = manager.detect_orphaned_worktrees()
    assert orphaned[0].task_id == "coding-1"
    assert manager.get_worktree("coding-1").status is WorktreeStatus.ORPHANED  # type: ignore[union-attr]
    assert not Path(profile.workspace_path).exists()


def test_cleanup_protects_active_dirty_and_untracked(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    manager = _manager(repo)
    plan = _plan(manager, repo)
    profile = manager.create_worktree(plan, "coding-1", "coding")
    with pytest.raises(WorktreeDirtyError):
        manager.cleanup_worktree("coding-1", confirm=True)
    manager.mark_worktree_completed("coding-1")
    Path(profile.workspace_path, "untracked.txt").write_text("x\n", encoding="utf-8")
    with pytest.raises(WorktreeDirtyError):
        manager.cleanup_worktree("coding-1", confirm=True)
    Path(profile.workspace_path, "untracked.txt").unlink()
    manager.cleanup_worktree("coding-1", confirm=True)
    assert not Path(profile.workspace_path).exists()


def test_main_dirty_is_rejected(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    manager = _manager(repo)
    plan = _plan(manager, repo)
    (repo / "dirty.txt").write_text("not committed\n", encoding="utf-8")
    with pytest.raises(WorktreeDirtyError):
        manager.create_worktree(plan, "coding-1", "coding")
    assert not (repo / ".dca" / "worktrees" / "coding-1").exists()


def test_cleanup_requires_confirmation(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    manager = _manager(repo)
    plan = _plan(manager, repo)
    manager.create_worktree(plan, "coding-1", "coding")
    with pytest.raises(WorktreeError):
        manager.cleanup_worktree("coding-1")


def test_executor_coding_writes_only_inside_worktree(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    store = TaskStore(repo / ".dca")
    plan = store.create_plan("worktree executor", repo)
    task = SubTask(
        task_id="coding-1",
        plan_id=plan.plan_id,
        title="edit",
        objective="edit shared.py",
        task_type="coding",
        assigned_agent=AgentRole.CODING,
        write_paths=("shared.py",),
        timeout_s=10,
    )
    store.save_task(task)
    manager = WorktreeManager(repo, store)
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {
                            "path": "shared.py",
                            "mode": "overwrite",
                            "new_string": "from worktree\n",
                        },
                        "id": "edit-1",
                    }
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    executor = SessionSubTaskExecutor(
        WorkspaceService(repo),
        model,
        approval_handler=AllowAll(),
        resources=ResourceManager(max_concurrency=1, max_read_concurrency=1),
        worktree_manager=manager,
    )
    result = executor(task, threading.Event())
    assert result.status is SubTaskStatus.SUCCEEDED
    assert (repo / "shared.py").read_text(encoding="utf-8") == "base\n"
    profile = manager.get_worktree("coding-1")
    assert profile is not None
    assert profile.status is WorktreeStatus.COMPLETED
    assert (
        Path(profile.workspace_path, "shared.py").read_text(encoding="utf-8") == "from worktree\n"
    )
