"""Thread-safe resource admission and workspace write locks."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from dca.cancel import CancelToken


class ResourceError(Exception):
    pass


class ResourceTimeout(ResourceError):
    pass


class ResourceCancelled(ResourceError):
    pass


@dataclass(frozen=True)
class ResourceEvent:
    event_type: str
    task_id: str
    plan_id: str
    agent_id: str
    workspace_id: str
    write: bool
    timestamp: str
    payload: dict[str, object] = field(default_factory=dict)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class ResourceSnapshot:
    running: int
    read_running: int
    write_running: int
    waiting: int
    locked_workspaces: tuple[str, ...]
    max_concurrency: int
    max_read_concurrency: int
    max_write_concurrency: int


class ResourceLease:
    """One admitted task's resource hold; release is idempotent."""

    def __init__(
        self,
        manager: ResourceManager,
        *,
        workspace_id: str,
        write: bool,
        agent_id: str = "",
        max_agent_concurrency: int | None = None,
        task_id: str = "",
        plan_id: str = "",
    ) -> None:
        self._manager = manager
        self.workspace_id = workspace_id
        self.write = write
        self.agent_id = agent_id
        self.max_agent_concurrency = max_agent_concurrency
        self.task_id = task_id
        self.plan_id = plan_id
        self._released = False
        self._lock = threading.Lock()

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        self._manager._release(self)

    def __enter__(self) -> ResourceLease:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()

    @property
    def released(self) -> bool:
        with self._lock:
            return self._released


class ResourceManager:
    def __init__(
        self,
        *,
        max_concurrency: int = 2,
        max_read_concurrency: int = 2,
        max_write_concurrency: int = 1,
        on_event: Callable[[ResourceEvent], None] | None = None,
    ) -> None:
        if max_concurrency < 1:
            raise ResourceError("max_concurrency 必须 >= 1")
        if max_read_concurrency < 0 or max_read_concurrency > max_concurrency:
            raise ResourceError("max_read_concurrency 必须在 0..max_concurrency")
        if max_write_concurrency < 0 or max_write_concurrency > max_concurrency:
            raise ResourceError("max_write_concurrency 必须在 0..max_concurrency")
        self.max_concurrency = max_concurrency
        self.max_read_concurrency = max_read_concurrency
        self.max_write_concurrency = max_write_concurrency
        self._condition = threading.Condition()
        self._running = 0
        self._read_running = 0
        self._write_running = 0
        self._waiting = 0
        self._workspace_writes: set[str] = set()
        self._agent_running: dict[str, int] = {}
        self._on_event = on_event

    def set_event_handler(self, handler: Callable[[ResourceEvent], None] | None) -> None:
        self._on_event = handler

    def acquire(
        self,
        workspace_id: str,
        *,
        write: bool,
        timeout_s: float | None = None,
        cancel_token: CancelToken | None = None,
        agent_id: str = "",
        max_agent_concurrency: int | None = None,
        task_id: str = "",
        plan_id: str = "",
    ) -> ResourceLease:
        workspace = workspace_id or "default"
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        started = time.monotonic()
        self._emit(
            "resource_waiting",
            task_id=task_id,
            plan_id=plan_id,
            agent_id=agent_id,
            workspace_id=workspace,
            write=write,
        )
        lease: ResourceLease | None = None
        with self._condition:
            self._waiting += 1
            try:
                while True:
                    if cancel_token is not None and cancel_token.is_set():
                        raise ResourceCancelled("资源等待已取消")
                    if self._can_grant(
                        workspace,
                        write,
                        agent_id=agent_id,
                        max_agent_concurrency=max_agent_concurrency,
                    ):
                        self._running += 1
                        if write:
                            self._write_running += 1
                            self._workspace_writes.add(workspace)
                        else:
                            self._read_running += 1
                        if agent_id:
                            self._agent_running[agent_id] = self._agent_running.get(agent_id, 0) + 1
                        lease = ResourceLease(
                            self,
                            workspace_id=workspace,
                            write=write,
                            agent_id=agent_id,
                            max_agent_concurrency=max_agent_concurrency,
                            task_id=task_id,
                            plan_id=plan_id,
                        )
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        raise ResourceTimeout(f"等待资源超时: workspace={workspace} write={write}")
                    wait_for = 0.05
                    if deadline is not None:
                        wait_for = max(0.0, min(wait_for, deadline - time.monotonic()))
                    self._condition.wait(timeout=wait_for)
            finally:
                self._waiting -= 1
        assert lease is not None
        self._emit(
            "resource_acquired",
            task_id=task_id,
            plan_id=plan_id,
            agent_id=agent_id,
            workspace_id=workspace,
            write=write,
            payload={"waited_s": round(time.monotonic() - started, 4)},
        )
        return lease

    def _can_grant(
        self,
        workspace: str,
        write: bool,
        *,
        agent_id: str = "",
        max_agent_concurrency: int | None = None,
    ) -> bool:
        if self._running >= self.max_concurrency:
            return False
        if (
            agent_id
            and max_agent_concurrency is not None
            and self._agent_running.get(agent_id, 0) >= max_agent_concurrency
        ):
            return False
        if write:
            if self._write_running >= self.max_write_concurrency:
                return False
            return workspace not in self._workspace_writes
        return self._read_running < self.max_read_concurrency

    def _release(self, lease: ResourceLease) -> None:
        with self._condition:
            if lease.write:
                if self._write_running > 0:
                    self._write_running -= 1
                self._workspace_writes.discard(lease.workspace_id)
            elif self._read_running > 0:
                self._read_running -= 1
            if lease.agent_id:
                remaining = self._agent_running.get(lease.agent_id, 0) - 1
                if remaining > 0:
                    self._agent_running[lease.agent_id] = remaining
                else:
                    self._agent_running.pop(lease.agent_id, None)
            if self._running > 0:
                self._running -= 1
            self._condition.notify_all()
        self._emit(
            "resource_released",
            task_id=lease.task_id,
            plan_id=lease.plan_id,
            agent_id=lease.agent_id,
            workspace_id=lease.workspace_id,
            write=lease.write,
        )

    def _emit(
        self,
        event_type: str,
        *,
        task_id: str,
        plan_id: str,
        agent_id: str,
        workspace_id: str,
        write: bool,
        payload: dict[str, object] | None = None,
    ) -> None:
        if self._on_event is None:
            return
        event = ResourceEvent(
            event_type=event_type,
            task_id=task_id,
            plan_id=plan_id,
            agent_id=agent_id,
            workspace_id=workspace_id,
            write=write,
            timestamp=_now(),
            payload=dict(payload or {}),
        )
        try:
            self._on_event(event)
        except Exception:  # noqa: BLE001 - monitoring must not break execution
            return

    def snapshot(self) -> ResourceSnapshot:
        with self._condition:
            return ResourceSnapshot(
                running=self._running,
                read_running=self._read_running,
                write_running=self._write_running,
                waiting=self._waiting,
                locked_workspaces=tuple(sorted(self._workspace_writes)),
                max_concurrency=self.max_concurrency,
                max_read_concurrency=self.max_read_concurrency,
                max_write_concurrency=self.max_write_concurrency,
            )


__all__ = [
    "ResourceCancelled",
    "ResourceError",
    "ResourceLease",
    "ResourceManager",
    "ResourceSnapshot",
    "ResourceTimeout",
]
