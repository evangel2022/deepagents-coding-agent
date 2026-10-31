"""Bounded, dependency-aware subtask scheduler.

The scheduler only knows task records and an executor callable.  It does not
invent progress: every status event is emitted from an actual transition.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import suppress
from typing import Protocol

from dca.multiagent.models import (
    MultiAgentConfig,
    MultiAgentRun,
    SubTask,
    SubTaskEvent,
    SubTaskResult,
    SubTaskStatus,
    validate_tasks,
)
from dca.multiagent.state import StatusTransition, TaskStateMachine

_TERMINAL = {
    SubTaskStatus.SUCCEEDED,
    SubTaskStatus.FAILED,
    SubTaskStatus.CANCELLED,
    SubTaskStatus.BLOCKED,
}


class SubTaskExecutor(Protocol):
    def __call__(self, task: SubTask, cancel: threading.Event) -> SubTaskResult: ...


class TaskScheduler:
    def __init__(
        self,
        tasks: list[SubTask],
        executor: SubTaskExecutor,
        *,
        config: MultiAgentConfig | None = None,
        on_event: Callable[[SubTaskEvent], None] | None = None,
        on_transition: Callable[[SubTask, StatusTransition], None] | None = None,
    ) -> None:
        self.config = config or MultiAgentConfig()
        self.config.validate()
        validate_tasks(tasks, max_tasks=self.config.max_tasks)
        self.tasks = {task.task_id: task for task in tasks}
        self.executor = executor
        self.on_event = on_event
        self.on_transition = on_transition
        self.events: list[SubTaskEvent] = []
        self._cancel_all = threading.Event()
        self._cancel_events: dict[str, threading.Event] = {
            task.task_id: threading.Event() for task in tasks
        }
        self._lock = threading.Lock()

    def cancel_all(self) -> None:
        self._cancel_all.set()
        for event in self._cancel_events.values():
            event.set()

    def cancel_task(self, task_id: str) -> bool:
        event = self._cancel_events.get(task_id)
        if event is None:
            return False
        event.set()
        task = self.tasks[task_id]
        if task.status not in _TERMINAL:
            self._set_status(task, SubTaskStatus.CANCELLED, error_type="cancelled", error="user")
            self._emit(task, "cancelled")
        return True

    def run(self) -> MultiAgentRun:
        started = time.monotonic()
        pool = ThreadPoolExecutor(max_workers=self.config.max_concurrency)
        futures: dict[str, Future[SubTaskResult]] = {}
        deadlines: dict[str, float] = {}
        calls = 0
        try:
            while True:
                self._promote_ready()
                self._block_after_failures()
                if self._cancel_all.is_set():
                    self._cancel_pending("cancelled by user")
                if self.config.total_timeout_s > 0 and (
                    time.monotonic() - started > self.config.total_timeout_s
                ):
                    self._cancel_pending("total timeout")
                    self._cancel_all.set()
                for task_id in list(futures):
                    future = futures[task_id]
                    if future.done():
                        futures.pop(task_id)
                        deadlines.pop(task_id, None)
                        self._handle_result(task_id, future)
                if self._cancel_all.is_set():
                    for task_id, future in list(futures.items()):
                        future.cancel()
                        task = self.tasks[task_id]
                        if task.status is not SubTaskStatus.CANCELLED:
                            self._set_status(
                                task,
                                SubTaskStatus.CANCELLED,
                                error_type="cancelled",
                                error="cancelled",
                            )
                            self._emit(task, "cancelled")
                        futures.pop(task_id, None)
                now = time.monotonic()
                for task_id, deadline in list(deadlines.items()):
                    if now > deadline:
                        event = self._cancel_events[task_id]
                        event.set()
                        task = self.tasks[task_id]
                        self._set_status(
                            task, SubTaskStatus.CANCELLED, error_type="timeout", error="timeout"
                        )
                        self._emit(task, "timeout")
                        futures.pop(task_id, None)
                        deadlines.pop(task_id, None)
                if not futures:
                    self._promote_ready()
                    runnable = self._schedule(pool, futures, deadlines)
                    if not runnable:
                        if all(task.status in _TERMINAL for task in self.tasks.values()):
                            break
                        # No runnable task can make progress (missing/failed
                        # dependency); mark the rest blocked instead of
                        # spinning forever.
                        self._block_pending("dependency unavailable")
                        break
                if futures:
                    wait(list(futures.values()), timeout=0.05)
                calls = sum(task.attempt_count for task in self.tasks.values())
                if calls > self.config.max_total_calls:
                    self._cancel_pending("total call budget exhausted")
                    self._cancel_all.set()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        tasks = tuple(self.tasks[key] for key in self.tasks)
        return MultiAgentRun(
            tasks=tasks, events=tuple(self.events), cancelled=self._cancel_all.is_set()
        )

    def _schedule(
        self,
        pool: ThreadPoolExecutor,
        futures: dict[str, Future[SubTaskResult]],
        deadlines: dict[str, float],
    ) -> bool:
        active_writes = any(self.tasks[task_id].is_write for task_id in futures)
        scheduled = False
        for task in self.tasks.values():
            if len(futures) >= self.config.max_concurrency:
                break
            if task.status is not SubTaskStatus.READY:
                continue
            if task.is_write and active_writes:
                continue
            if task.is_write and self.config.max_write_concurrency < 1:
                continue
            task.attempt_count += 1
            self._set_status(task, SubTaskStatus.RUNNING)
            self._emit(task, "running", attempt=task.attempt_count)
            event = self._cancel_events[task.task_id]
            future = pool.submit(self.executor, task, event)
            futures[task.task_id] = future
            deadlines[task.task_id] = time.monotonic() + task.timeout_s
            active_writes = active_writes or task.is_write
            scheduled = True
        return scheduled

    def _handle_result(self, task_id: str, future: Future[SubTaskResult]) -> None:
        task = self.tasks[task_id]
        if task.status is SubTaskStatus.CANCELLED:
            return
        try:
            result = future.result()
        except Exception as exc:  # noqa: BLE001 - executor failure is a task failure
            result = SubTaskResult(
                task_id=task_id,
                status=SubTaskStatus.FAILED,
                summary=f"{type(exc).__name__}: {exc}",
                error_type=type(exc).__name__,
                error=str(exc),
                retryable=False,
            )
        if result.retryable and task.attempt_count <= self.config.max_retries:
            task.result = result
            task.error = result.error
            task.error_type = result.error_type
            self._set_status(task, SubTaskStatus.PENDING, retry=True, reason="retryable failure")
            self._emit(task, "retry", attempt=task.attempt_count)
            return
        task.result = result
        task.error = result.error
        task.error_type = result.error_type
        task.verification_evidence = result.evidence
        task.actual_usage = dict(result.actual_usage)
        self._set_status(task, result.status)
        self._emit(task, result.status.value)

    def _promote_ready(self) -> None:
        for task in self.tasks.values():
            if task.status is not SubTaskStatus.PENDING:
                continue
            if all(self.tasks[dep].status is SubTaskStatus.SUCCEEDED for dep in task.dependencies):
                self._set_status(task, SubTaskStatus.READY)

    def _block_after_failures(self) -> None:
        failed = {
            task.task_id
            for task in self.tasks.values()
            if task.status in {SubTaskStatus.FAILED, SubTaskStatus.CANCELLED, SubTaskStatus.BLOCKED}
        }
        changed = True
        while changed:
            changed = False
            for task in self.tasks.values():
                if task.status is not SubTaskStatus.PENDING:
                    continue
                if any(dep in failed for dep in task.dependencies):
                    self._set_status(task, SubTaskStatus.BLOCKED, error="dependency failed")
                    self._emit(task, "blocked")
                    failed.add(task.task_id)
                    changed = True

    def _block_pending(self, reason: str) -> None:
        for task in self.tasks.values():
            if task.status is SubTaskStatus.PENDING:
                self._set_status(task, SubTaskStatus.BLOCKED, error=reason)
                self._emit(task, "blocked")

    def _cancel_pending(self, reason: str) -> None:
        for task in self.tasks.values():
            if task.status not in _TERMINAL:
                self._set_status(
                    task, SubTaskStatus.CANCELLED, error_type="cancelled", error=reason
                )
                self._emit(task, "cancelled")
                self._cancel_events[task.task_id].set()

    def _set_status(
        self,
        task: SubTask,
        status: SubTaskStatus,
        *,
        error_type: str = "",
        error: str = "",
        reason: str = "",
        safe_recovery: bool = False,
        retry: bool = False,
    ) -> None:
        old = task.status
        transition = TaskStateMachine.transition(
            old,
            status,
            reason=reason,
            safe_recovery=safe_recovery,
            retry=retry,
        )
        if error_type:
            task.error_type = error_type
        if error:
            task.error = error
        if self.on_transition is not None:
            # Persist before publishing/mutating the in-memory success state.
            self.on_transition(task, transition)
        task.status = status
        task.updated_at = transition.timestamp
        if status is SubTaskStatus.RUNNING and not task.started_at:
            task.started_at = transition.timestamp
        if status in _TERMINAL or status is SubTaskStatus.INTERRUPTED:
            task.finished_at = transition.timestamp

    def _emit(self, task: SubTask, message: str, *, attempt: int = 0) -> None:
        event = SubTaskEvent(
            task_id=task.task_id,
            status=task.status,
            message=message,
            attempt=attempt or task.attempt_count,
        )
        self.events.append(event)
        if self.on_event is not None:
            with suppress(Exception):
                self.on_event(event)


__all__ = ["SubTaskExecutor", "TaskScheduler"]
