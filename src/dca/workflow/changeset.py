"""Planned change scope, baseline snapshot, dirty-file protection, and diffs."""

from __future__ import annotations

import difflib
import hashlib
import os
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from dca.errors import ChangeScopeError, DirtyWorkspaceError
from dca.events.types import utc_now_iso
from dca.services.workspace import WorkspaceService
from dca.workflow.models import ChangeSet, FileChange

_IGNORED_DIRS = {
    ".git",
    ".dca",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    "dist",
    "build",
    "target",
    "coverage",
    ".tmp_parent",
    ".tmp_codebase_eval",
    ".acceptance_ws",
    ".acceptance_outside",
}
_MAX_SCAN_FILES = 5000
_MAX_HASH_BYTES = 2 * 1024 * 1024
_MAX_DIFF_TEXT = 200_000


@dataclass(frozen=True)
class _Snapshot:
    sha256: str
    size: int
    mtime_ns: int
    text: str | None


class ChangeSetManager:
    """Enforce an explicit planned scope and preserve pre-existing user edits.

    ``protect_dirty`` is intentionally conservative: a target with uncommitted
    changes is blocked rather than overwritten.  The caller may inspect
    ``dirty_allowed`` and explicitly decide to stop; this class never stashes,
    checks out, resets, or cleans anything.
    """

    def __init__(
        self,
        workspace: WorkspaceService,
        allowed_files: tuple[str, ...] | list[str],
        *,
        protect_dirty: bool = True,
        max_files: int = _MAX_SCAN_FILES,
    ) -> None:
        self.workspace = workspace
        self.protect_dirty = protect_dirty
        self.max_files = max_files
        normalized: list[str] = []
        for raw in allowed_files:
            resolved = workspace.resolve(raw)
            if resolved.is_dir:
                raise ChangeScopeError(
                    f"变更范围必须是文件，不能是目录: {raw}",
                    reason="scope_is_directory",
                )
            normalized.append(resolved.relative)
        self.allowed_files = tuple(sorted(dict.fromkeys(normalized)))
        self._allowed_set = set(self.allowed_files)
        self.git_status_before = self._git_status()
        self.dirty_paths = tuple(sorted(self._parse_git_paths(self.git_status_before)))
        self.baseline_at = utc_now_iso()
        self._baseline, self._baseline_truncated = self._snapshot_all(text_paths=self._allowed_set)

    @property
    def dirty_allowed(self) -> tuple[str, ...]:
        return tuple(path for path in self.allowed_files if path in set(self.dirty_paths))

    def assert_write_allowed(self, path: str) -> None:
        resolved = self.workspace.resolve(path)
        relative = resolved.relative
        if relative not in self._allowed_set:
            raise ChangeScopeError(
                f"写入超出本轮计划范围: {relative}",
                reason="outside_change_scope",
                detail={"path": relative, "allowed_files": list(self.allowed_files)},
            )
        if resolved.protected_rule is not None:
            raise ChangeScopeError(
                f"计划路径受保护: {relative}",
                reason="protected_path",
                detail={"path": relative, "rule": resolved.protected_rule},
            )
        if self.protect_dirty and relative in set(self.dirty_paths):
            raise DirtyWorkspaceError(
                f"目标已有未提交修改，拒绝自动覆盖: {relative}",
                reason="dirty_target",
                detail={"path": relative},
            )

    def collect(self) -> ChangeSet:
        after, after_truncated = self._snapshot_all(text_paths=self._allowed_set)
        changes: list[FileChange] = []
        unplanned: list[FileChange] = []
        for path in sorted(set(self._baseline) | set(after)):
            before = self._baseline.get(path)
            current = after.get(path)
            before_sha = before.sha256 if before else None
            after_sha = current.sha256 if current else None
            if before_sha == after_sha:
                continue
            allowed = path in self._allowed_set
            planned = allowed
            diff = self._make_diff(path, before, current) if allowed else ""
            added, removed = _count_diff_lines(diff)
            change = FileChange(
                path=path,
                before_sha256=before_sha,
                after_sha256=after_sha,
                diff=diff,
                added_lines=added,
                removed_lines=removed,
                created=before is None and current is not None,
                deleted=before is not None and current is None,
                allowed=allowed,
                planned=planned,
                before_text=before.text if before else None,
                after_text=current.text if current else None,
            )
            if allowed:
                changes.append(change)
            else:
                unplanned.append(change)
        git_after = self._git_status()
        truncated = self._baseline_truncated or after_truncated
        return ChangeSet(
            changes=tuple(changes),
            unplanned=tuple(unplanned),
            dirty_paths=self.dirty_paths,
            allowed_files=self.allowed_files,
            git_status_before=self.git_status_before,
            git_status_after=git_after,
            baseline_at=self.baseline_at,
            scope_ok=not unplanned and not truncated,
            scan_truncated=truncated,
        )

    def _snapshot_all(self, *, text_paths: set[str]) -> tuple[dict[str, _Snapshot], bool]:
        snapshots: dict[str, _Snapshot] = {}
        truncated = False
        for current, dirnames, filenames in os.walk(self.workspace.root, followlinks=False):
            current_path = Path(current)
            dirnames[:] = sorted(
                [
                    name
                    for name in dirnames
                    if name.casefold() not in _IGNORED_DIRS
                    and not (current_path / name).is_symlink()
                ],
                key=str.casefold,
            )
            for filename in sorted(filenames, key=str.casefold):
                if len(snapshots) >= self.max_files:
                    truncated = True
                    break
                path = current_path / filename
                if path.is_symlink():
                    continue
                try:
                    relative = path.relative_to(self.workspace.root).as_posix()
                except ValueError:
                    continue
                try:
                    snapshots[relative] = self._snapshot(path, text=relative in text_paths)
                except OSError:
                    continue
            if truncated:
                break
        return snapshots, truncated

    def _snapshot(self, path: Path, *, text: bool) -> _Snapshot:
        stat = path.stat()
        size = int(stat.st_size)
        if size > _MAX_HASH_BYTES:
            digest = hashlib.sha256(f"{size}:{stat.st_mtime_ns}".encode()).hexdigest()
            return _Snapshot(digest, size, int(stat.st_mtime_ns), None)
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        content = None
        if text and b"\x00" not in data[:8192]:
            content = data[:_MAX_DIFF_TEXT].decode("utf-8", errors="replace")
        return _Snapshot(digest, size, int(stat.st_mtime_ns), content)

    @staticmethod
    def _make_diff(path: str, before: _Snapshot | None, after: _Snapshot | None) -> str:
        if before is None or after is None:
            return f"--- {path}\n+++ {path}\n(file {'created' if before is None else 'deleted'})"
        if before.text is None or after.text is None:
            return f"--- {path}\n+++ {path}\n(binary or oversized content changed)"
        before_lines = before.text.splitlines(keepends=True)
        after_lines = after.text.splitlines(keepends=True)
        return "".join(
            difflib.unified_diff(
                before_lines,
                after_lines,
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
                lineterm="",
            )
        )

    def _git_status(self) -> str:
        try:
            completed = subprocess.run(
                ["git", "status", "--porcelain=v1", "--untracked-files=all"],
                cwd=self.workspace.root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return "<git unavailable>"
        if completed.returncode != 0:
            return "<not a git repository>"
        return completed.stdout

    @staticmethod
    def _parse_git_paths(status: str) -> set[str]:
        paths: set[str] = set()
        for line in status.splitlines():
            if len(line) < 4:
                continue
            value = line[3:].strip().strip('"')
            if " -> " in value:
                value = value.split(" -> ", 1)[1]
            if value:
                paths.add(value.replace("\\", "/"))
        return paths


def _count_diff_lines(diff: str) -> tuple[int, int]:
    added = 0
    removed = 0
    for line in diff.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed


def current_timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
