"""LangGraph SQLite checkpoint storage and version checks.

The Agent checkpoint and the DCA event log are deliberately separate:
- checkpoint = resumable graph state (LangGraph)
- events = what happened (DCA JSONL)

A checkpoint is never used as an audit record, and an application-level Turn
record is never assumed to prove that a subprocess finished.
"""

from __future__ import annotations

import importlib.metadata
import sqlite3
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver

from dca.errors import (
    CheckpointCorruptError,
    CheckpointIncompatibleError,
    CheckpointMissingError,
)

CHECKPOINT_FORMAT = 1


@dataclass(frozen=True)
class CheckpointRef:
    thread_id: str
    checkpoint_id: str | None
    checkpoint_ns: str | None
    path: Path
    version: dict[str, Any]
    next_nodes: tuple[str, ...]


class CheckpointStore:
    def __init__(self, path: Path, *, require_existing: bool = False) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if require_existing and not self.path.exists():
            raise CheckpointMissingError(
                f"checkpoint 数据库不存在: {self.path}",
                detail={"path": str(self.path)},
            )
        try:
            self._context = SqliteSaver.from_conn_string(str(self.path))
            self.saver: SqliteSaver = self._context.__enter__()
            self.saver.setup()
        except (sqlite3.DatabaseError, OSError, ValueError) as exc:
            raise CheckpointCorruptError(
                f"无法打开 checkpoint 数据库 {self.path}: {exc}",
                detail={"path": str(self.path)},
            ) from exc

    def version(self) -> dict[str, Any]:
        return {
            "dca_checkpoint_format": CHECKPOINT_FORMAT,
            "langgraph_checkpoint": _package_version("langgraph-checkpoint"),
            "langgraph_checkpoint_sqlite": _package_version("langgraph-checkpoint-sqlite"),
        }

    def validate(
        self,
        thread_id: str,
        *,
        expected_version: dict[str, Any] | None = None,
    ) -> CheckpointRef:
        current = self.version()
        if expected_version:
            for key in (
                "dca_checkpoint_format",
                "langgraph_checkpoint",
                "langgraph_checkpoint_sqlite",
            ):
                if expected_version.get(key) != current.get(key):
                    raise CheckpointIncompatibleError(
                        "checkpoint 版本不兼容，拒绝自动恢复",
                        detail={
                            "key": key,
                            "expected": expected_version.get(key),
                            "current": current.get(key),
                        },
                    )
        try:
            item = self.saver.get_tuple({"configurable": {"thread_id": thread_id}})
        except (sqlite3.DatabaseError, ValueError, TypeError) as exc:
            raise CheckpointCorruptError(
                f"checkpoint 无法读取: {exc}",
                detail={"thread_id": thread_id, "path": str(self.path)},
            ) from exc
        if item is None:
            raise CheckpointMissingError(
                f"找不到 thread 的 checkpoint: {thread_id}",
                detail={"thread_id": thread_id, "path": str(self.path)},
            )
        configurable = item.config.get("configurable", {})
        next_nodes = tuple(getattr(item, "pending_writes", None) or ())  # not used for graph next
        del next_nodes
        return CheckpointRef(
            thread_id=thread_id,
            checkpoint_id=configurable.get("checkpoint_id"),
            checkpoint_ns=configurable.get("checkpoint_ns"),
            path=self.path,
            version=current,
            next_nodes=(),
        )

    def get_state(self, thread_id: str) -> Any:
        try:
            return self.saver.get_tuple({"configurable": {"thread_id": thread_id}})
        except (sqlite3.DatabaseError, ValueError, TypeError) as exc:
            raise CheckpointCorruptError(
                f"checkpoint 无法读取: {exc}",
                detail={"thread_id": thread_id, "path": str(self.path)},
            ) from exc

    def close(self) -> None:
        with suppress(Exception):
            self._context.__exit__(None, None, None)


def _package_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "missing"
