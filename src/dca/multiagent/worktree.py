"""Safe Git Worktree lifecycle for coding subagents.

All Git calls use an argv array (never a shell), a fixed repository root, a
timeout, and captured stdout/stderr.  Task worktrees live under
``<repo>/.dca/worktrees`` and are never deleted automatically.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from dca.multiagent.store import TaskStore


class WorktreeError(Exception):
    pass


class WorktreePathError(WorktreeError):
    pass


class WorktreeGitError(WorktreeError):
    pass


class WorktreeConflictError(WorktreeError):
    pass


class WorktreeBaselineError(WorktreeError):
    pass


class WorktreeDirtyError(WorktreeError):
    pass


class WorktreeTimeout(WorktreeError):
    pass


class WorktreeStatus(StrEnum):
    CREATING = "creating"
    ACTIVE = "active"
    COMPLETED = "completed"
    FAILED = "failed"
    NEEDS_CLEANUP = "needs_cleanup"
    ORPHANED = "orphaned"


@dataclass(frozen=True)
class WorktreeProfile:
    worktree_id: str
    plan_id: str
    task_id: str
    agent_id: str
    workspace_path: str
    branch_name: str
    base_commit: str
    status: WorktreeStatus
    created_at: str
    updated_at: str
    last_error: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "worktree_id": self.worktree_id,
            "plan_id": self.plan_id,
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "workspace_path": self.workspace_path,
            "branch_name": self.branch_name,
            "base_commit": self.base_commit,
            "status": self.status.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_error": self.last_error,
        }


@dataclass(frozen=True)
class WorktreeInspection:
    profile: WorktreeProfile
    exists: bool
    registered: bool
    head_commit: str = ""
    dirty: bool = False
    untracked: bool = False
    error: str = ""


_TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class WorktreeManager:
    def __init__(
        self,
        repo_root: str | Path,
        store: TaskStore,
        *,
        git: str = "git",
        worktrees_root: str | Path | None = None,
        timeout_s: float = 30.0,
        baseline_required_paths: tuple[str, ...] = (),
        require_clean_main: bool = True,
    ) -> None:
        self.repo_root = Path(repo_root).resolve(strict=True)
        self.store = store
        self.git = git
        self.timeout_s = timeout_s
        self.worktrees_root = (
            Path(worktrees_root).resolve()
            if worktrees_root is not None
            else self.repo_root / ".dca" / "worktrees"
        )
        if not self._within(self.repo_root, self.worktrees_root):
            raise WorktreePathError(f"Worktree 根目录必须位于仓库内: {self.worktrees_root}")
        if not (self.repo_root / ".git").exists():
            raise WorktreeError(f"不是 Git 仓库: {self.repo_root}")
        self.baseline_required_paths = tuple(baseline_required_paths)
        self.require_clean_main = require_clean_main

    # ------------------------------------------------------------------ git
    def _git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
    ) -> str:
        try:
            completed = subprocess.run(
                [self.git, *args],
                cwd=str(cwd or self.repo_root),
                capture_output=True,
                text=True,
                timeout=timeout_s or self.timeout_s,
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise WorktreeTimeout(f"Git 命令超时: git {' '.join(args)}") from exc
        except OSError as exc:
            raise WorktreeGitError(f"无法执行 Git: {exc}") from exc
        if completed.returncode != 0:
            raise WorktreeGitError(
                f"Git 失败({completed.returncode}): git {' '.join(args)}\n"
                f"{completed.stderr.strip()}"
            )
        return completed.stdout

    def _git_status(self, path: Path) -> str:
        return self._git(["status", "--porcelain", "--untracked-files=all"], cwd=path)

    # ------------------------------------------------------------- lifecycle
    def create_worktree(
        self,
        plan_id: str,
        task_id: str,
        agent_id: str,
        *,
        base_commit: str = "HEAD",
        branch_name: str | None = None,
    ) -> WorktreeProfile:
        self._validate_task_id(task_id)
        existing = self.get_worktree(task_id)
        if existing is not None:
            if existing.status in {
                WorktreeStatus.ACTIVE,
                WorktreeStatus.COMPLETED,
                WorktreeStatus.FAILED,
                WorktreeStatus.NEEDS_CLEANUP,
            } and self.validate_worktree(existing):
                if existing.status is WorktreeStatus.ACTIVE:
                    return existing
                self.store.update_worktree_status(task_id, WorktreeStatus.ACTIVE)
                resumed = self.get_worktree(task_id)
                assert resumed is not None
                return resumed
            raise WorktreeConflictError(
                f"任务已有 Worktree 记录，拒绝重复创建: {task_id} ({existing.status.value})"
            )
        branch = branch_name or f"dca/task/{task_id}"
        self._validate_branch(branch)
        self._check_main_clean()
        path = self.worktrees_root / task_id
        if not self._within(self.worktrees_root, path):
            raise WorktreePathError(f"Worktree 路径越界: {path}")
        if path.exists():
            raise WorktreeConflictError(f"Worktree 目录已存在: {path}")
        self._check_branch_absent(branch)
        commit = self._resolve_commit(base_commit)
        self._check_baseline(commit)
        self.worktrees_root.mkdir(parents=True, exist_ok=True)
        self._git(["worktree", "add", "-b", branch, str(path), commit])
        profile = self._new_profile(
            plan_id=plan_id,
            task_id=task_id,
            agent_id=agent_id,
            path=path,
            branch=branch,
            base_commit=commit,
        )
        try:
            self.store.save_worktree(profile)
        except Exception:
            # Leave the Git worktree in place for diagnosis; no destructive rollback.
            raise
        return profile

    def get_worktree(self, task_id: str) -> WorktreeProfile | None:
        return cast(WorktreeProfile | None, self.store.get_worktree(task_id))

    def list_worktrees(self, plan_id: str | None = None) -> list[WorktreeProfile]:
        return cast(list[WorktreeProfile], self.store.list_worktrees(plan_id=plan_id))

    def validate_worktree(self, profile: WorktreeProfile) -> bool:
        path = Path(profile.workspace_path)
        if not self._within(self.worktrees_root, path) or not path.is_dir():
            return False
        try:
            listing = self._git(["worktree", "list", "--porcelain"])
        except WorktreeError:
            return False
        registered = {
            self._normalize(line[len("worktree ") :])
            for line in listing.splitlines()
            if line.startswith("worktree ")
        }
        return self._normalize(path) in registered

    def get_worktree_status(self, task_id: str) -> WorktreeInspection:
        profile = self.get_worktree(task_id)
        if profile is None:
            raise WorktreeError(f"Worktree 不存在: {task_id}")
        path = Path(profile.workspace_path)
        inspection = WorktreeInspection(
            profile=profile,
            exists=path.is_dir(),
            registered=self.validate_worktree(profile),
        )
        if not inspection.exists:
            return inspection
        try:
            inspection = WorktreeInspection(
                profile=profile,
                exists=True,
                registered=inspection.registered,
                head_commit=self._git(["rev-parse", "HEAD"], cwd=path).strip(),
            )
            status = self._git_status(path)
            inspection = WorktreeInspection(
                profile=profile,
                exists=True,
                registered=inspection.registered,
                head_commit=inspection.head_commit,
                dirty=bool(status.strip()),
                untracked=any(line.startswith("??") for line in status.splitlines()),
            )
        except WorktreeError as exc:
            inspection = WorktreeInspection(
                profile=profile,
                exists=True,
                registered=inspection.registered,
                error=str(exc),
            )
        return inspection

    def mark_worktree_completed(self, task_id: str) -> WorktreeProfile:
        return self._set_status(task_id, WorktreeStatus.COMPLETED)

    def mark_worktree_failed(self, task_id: str, error: str) -> WorktreeProfile:
        return self._set_status(task_id, WorktreeStatus.FAILED, last_error=error)

    def detect_orphaned_worktrees(self) -> list[WorktreeProfile]:
        orphaned: list[WorktreeProfile] = []
        for profile in self.list_worktrees():
            if profile.status in {WorktreeStatus.COMPLETED, WorktreeStatus.ORPHANED}:
                continue
            if not self.validate_worktree(profile):
                orphaned.append(
                    self._set_status(
                        profile.task_id,
                        WorktreeStatus.ORPHANED,
                        last_error="Worktree 目录或 Git 登记缺失",
                    )
                )
        return orphaned

    def cleanup_worktree(self, task_id: str, *, confirm: bool = False) -> None:
        """Manual cleanup only; never force and never remove dirty trees."""
        if not confirm:
            raise WorktreeError("清理需要显式 confirm=True")
        profile = self.get_worktree(task_id)
        if profile is None:
            raise WorktreeError(f"Worktree 不存在: {task_id}")
        if profile.status is WorktreeStatus.ACTIVE:
            raise WorktreeDirtyError("active Worktree 不允许自动清理")
        path = Path(profile.workspace_path)
        if not self._within(self.worktrees_root, path):
            raise WorktreePathError(f"拒绝清理越界路径: {path}")
        if not path.is_dir():
            raise WorktreeError(f"Worktree 目录不存在: {path}")
        status = self._git_status(path)
        if status.strip():
            raise WorktreeDirtyError("Worktree 有未提交修改/未跟踪文件，拒绝清理")
        self._git(["worktree", "remove", str(path)], cwd=self.repo_root)

    # --------------------------------------------------------------- helpers
    def _set_status(
        self,
        task_id: str,
        status: WorktreeStatus,
        *,
        last_error: str = "",
    ) -> WorktreeProfile:
        profile = self.get_worktree(task_id)
        if profile is None:
            raise WorktreeError(f"Worktree 不存在: {task_id}")
        updated = self.store.update_worktree_status(task_id, status, last_error=last_error)
        return cast(WorktreeProfile, updated)

    def _new_profile(
        self,
        *,
        plan_id: str,
        task_id: str,
        agent_id: str,
        path: Path,
        branch: str,
        base_commit: str,
    ) -> WorktreeProfile:
        from datetime import UTC, datetime

        now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        return WorktreeProfile(
            worktree_id=f"wt-{task_id}",
            plan_id=plan_id,
            task_id=task_id,
            agent_id=agent_id,
            workspace_path=str(path),
            branch_name=branch,
            base_commit=base_commit,
            status=WorktreeStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        )

    def _resolve_commit(self, base_commit: str) -> str:
        self._validate_commitish(base_commit)
        output = self._git(["rev-parse", "--verify", f"{base_commit}^{{commit}}"])
        commit = output.strip()
        if not re.fullmatch(r"[0-9a-fA-F]{40,64}", commit):
            raise WorktreeBaselineError(f"无效基线 commit: {base_commit}")
        return commit

    def _check_baseline(self, commit: str) -> None:
        for relative in self.baseline_required_paths:
            safe = Path(relative)
            if safe.is_absolute() or ".." in safe.parts:
                raise WorktreeBaselineError(f"非法基线路径: {relative}")
            try:
                self._git(["cat-file", "-e", f"{commit}:{safe.as_posix()}"])
            except WorktreeError as exc:
                raise WorktreeBaselineError(f"基线 {commit} 不包含所需代码: {relative}") from exc

    def _check_main_clean(self) -> None:
        if not self.require_clean_main:
            return
        status = self._git_status(self.repo_root)
        if status.strip():
            raise WorktreeDirtyError("主工作区有未提交修改；拒绝从当前状态创建任务 Worktree")

    def _check_branch_absent(self, branch: str) -> None:
        try:
            self._git(["show-ref", "--verify", f"refs/heads/{branch}"])
        except WorktreeError:
            return
        raise WorktreeConflictError(f"分支已存在: {branch}")

    @staticmethod
    def _validate_task_id(task_id: str) -> None:
        if not _TASK_RE.fullmatch(task_id):
            raise WorktreePathError(f"非法 task_id: {task_id!r}")

    @staticmethod
    def _validate_branch(branch: str) -> None:
        if not re.fullmatch(r"dca/task/[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", branch):
            raise WorktreePathError(f"非法 Worktree 分支名: {branch!r}")

    @staticmethod
    def _validate_commitish(value: str) -> None:
        if not value or value.startswith("-") or ".." in value or "\x00" in value:
            raise WorktreeBaselineError(f"非法基线: {value!r}")

    @staticmethod
    def _normalize(path: str | Path) -> str:
        return os.path.normcase(os.path.abspath(str(path)))

    @classmethod
    def _within(cls, root: Path, target: Path) -> bool:
        try:
            return os.path.commonpath(
                [cls._normalize(root), cls._normalize(target)]
            ) == cls._normalize(root)
        except ValueError:
            return False


__all__ = [
    "WorktreeBaselineError",
    "WorktreeConflictError",
    "WorktreeDirtyError",
    "WorktreeError",
    "WorktreeGitError",
    "WorktreeInspection",
    "WorktreeManager",
    "WorktreePathError",
    "WorktreeProfile",
    "WorktreeStatus",
    "WorktreeTimeout",
]
