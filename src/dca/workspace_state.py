"""Persistent workspace selection and safe candidate validation.

The TUI may switch the agent's workspace, but the switch must be a real
runtime-context switch: a new ``WorkspaceService`` and ``SessionService`` are
created before the next task.  This module owns path validation, recent-list
persistence, and the atomic config replacement; it never edits project files.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from dca.errors import DcaError, WorkspaceError
from dca.model_config import workspace_config_path
from dca.services.workspace import WorkspaceService


@dataclass(frozen=True)
class WorkspaceConfig:
    version: int = 1
    default_workspace: str = ""
    recent: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "default_workspace": self.default_workspace,
            "recent": list(self.recent),
        }


@dataclass(frozen=True)
class WorkspaceCandidate:
    requested: str
    root: Path
    created: bool
    readable: bool
    writable: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested": self.requested,
            "root": str(self.root),
            "created": self.created,
            "readable": self.readable,
            "writable": self.writable,
        }


def default_workspace_state_path(workspace_root: str | Path) -> Path:
    """Keep state beside the existing workspace-local model config.

    The state file is copied to a newly selected workspace on a successful
    switch, so restarting from that directory can recover it even in a
    workspace-write-only sandbox.
    """

    return workspace_config_path(workspace_root).with_name("workspaces.json")


class WorkspaceConfigStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> WorkspaceConfig:
        if not self.path.exists():
            return WorkspaceConfig()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkspaceError(
                f"无法读取工作区配置 {self.path}: {exc}",
                error_type="workspace_config_corrupt",
            ) from exc
        if not isinstance(raw, dict):
            raise WorkspaceError("工作区配置根必须是对象", error_type="workspace_config_corrupt")
        default = raw.get("default_workspace", "")
        recent = raw.get("recent", [])
        if not isinstance(default, str) or not isinstance(recent, list):
            raise WorkspaceError("工作区配置字段类型错误", error_type="workspace_config_corrupt")
        return WorkspaceConfig(
            version=int(raw.get("version", 1)),
            default_workspace=default,
            recent=tuple(str(item) for item in recent if isinstance(item, str)),
        )

    def save(self, config: WorkspaceConfig) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise WorkspaceError(
                f"无法创建工作站配置目录 {self.path.parent}: {exc}",
                error_type="workspace_config_write_failed",
            ) from exc
        text = json.dumps(config.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=".dca-workspace-", suffix=".tmp", dir=self.path.parent
            )
        except OSError as exc:
            raise WorkspaceError(
                f"无法创建工作站配置临时文件: {exc}",
                error_type="workspace_config_write_failed",
            ) from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except OSError as exc:
            with suppress(OSError):
                os.unlink(tmp_name)
            raise WorkspaceError(
                f"无法写入工作站配置 {self.path}: {exc}",
                error_type="workspace_config_write_failed",
            ) from exc


class WorkspaceManager:
    def __init__(
        self,
        current: WorkspaceService,
        *,
        state_path: str | Path | None = None,
    ) -> None:
        self.current = current
        self.store = WorkspaceConfigStore(state_path or default_workspace_state_path(current.root))
        self.config_error: WorkspaceError | None = None
        try:
            self._config = self.store.load()
        except WorkspaceError as exc:
            self.config_error = exc
            self._config = WorkspaceConfig()
        self._config = self._with_current(self._config)

    @property
    def config(self) -> WorkspaceConfig:
        return self._config

    @property
    def recent(self) -> tuple[str, ...]:
        return self._config.recent

    def save_current(self) -> None:
        """Persist the initial/current workspace without changing it."""
        if self.config_error is not None:
            raise self.config_error
        self.store.save(self._config)
        mirror = WorkspaceConfigStore(default_workspace_state_path(self.current.root))
        if os.path.normcase(str(mirror.path)) != os.path.normcase(str(self.store.path)):
            with suppress(WorkspaceError, OSError):
                mirror.save(self._config)

    def validate_candidate(self, raw: str, *, create: bool = False) -> WorkspaceCandidate:
        text = raw.strip()
        if not text:
            raise WorkspaceError("工作区路径不能为空", error_type="workspace_empty")
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            raise WorkspaceError("工作区必须是绝对路径", error_type="workspace_not_absolute")
        existed = candidate.exists()
        if not existed:
            if not create:
                raise WorkspaceError(
                    f"工作区目录不存在: {candidate}",
                    error_type="workspace_not_found",
                )
            try:
                candidate.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise WorkspaceError(
                    f"无法新建工作区目录 {candidate}: {exc}",
                    error_type="workspace_create_failed",
                ) from exc
        try:
            root = WorkspaceService(candidate).root
        except (OSError, DcaError) as exc:
            raise WorkspaceError(
                f"工作区不可用: {candidate}: {exc}",
                error_type="workspace_unavailable",
            ) from exc

        probe = root / f".dca-workspace-probe-{uuid.uuid4().hex}.tmp"
        readable = writable = False
        try:
            probe.write_text("dca workspace probe\n", encoding="utf-8")
            readable = probe.read_text(encoding="utf-8") == "dca workspace probe\n"
            writable = True
        except OSError as exc:
            if isinstance(exc, PermissionError):
                raise WorkspaceError(
                    f"工作区没有读取/写入权限: {root}: {exc}. "
                    "当前进程可能运行在受限沙箱（例如 DSH workspace-write），"
                    "只能选择允许目录；请退出受限沙箱/切换完整权限，"
                    "或选择当前工作区内的目录。",
                    error_type="workspace_not_writable",
                ) from exc
            raise WorkspaceError(
                f"工作区没有读取/写入权限: {root}: {exc}",
                error_type="workspace_not_writable",
            ) from exc
        finally:
            with suppress(OSError):
                probe.unlink()
        if not readable or not writable:
            raise WorkspaceError(
                f"工作区没有读取/写入权限: {root}",
                error_type="workspace_not_writable",
            )
        return WorkspaceCandidate(
            requested=text,
            root=root,
            created=not existed,
            readable=readable,
            writable=writable,
        )

    def switch(self, raw: str, *, create: bool = False) -> WorkspaceCandidate:
        if self.config_error is not None:
            raise self.config_error
        candidate = self.validate_candidate(raw, create=create)
        next_config = replace(
            self._config,
            default_workspace=str(candidate.root),
            recent=self._recent_for(candidate.root),
        )
        # Persist before changing current: a config failure leaves the old
        # workspace selected.  Mirror to the new workspace so restarting from
        # there also recovers the recent list.
        self.store.save(next_config)
        mirror = WorkspaceConfigStore(default_workspace_state_path(candidate.root))
        if os.path.normcase(str(mirror.path)) != os.path.normcase(str(self.store.path)):
            with suppress(WorkspaceError, OSError):
                mirror.save(next_config)
        self.current = WorkspaceService(candidate.root)
        self._config = next_config
        return candidate

    def _with_current(self, config: WorkspaceConfig) -> WorkspaceConfig:
        recent = self._merge_recent(str(self.current.root), config.recent)
        return replace(config, default_workspace=str(self.current.root), recent=recent)

    def _recent_for(self, root: Path) -> tuple[str, ...]:
        return self._merge_recent(str(root), self._config.recent)

    @staticmethod
    def _merge_recent(current: str, previous: tuple[str, ...]) -> tuple[str, ...]:
        result: list[str] = []
        seen: set[str] = set()
        for item in (current, *previous):
            key = os.path.normcase(os.path.abspath(item))
            if key in seen:
                continue
            seen.add(key)
            result.append(item)
        return tuple(result[:8])


__all__ = [
    "WorkspaceCandidate",
    "WorkspaceConfig",
    "WorkspaceConfigStore",
    "WorkspaceManager",
    "default_workspace_state_path",
]
