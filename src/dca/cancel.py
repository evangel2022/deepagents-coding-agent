"""A tiny cancellation primitive shared by the session, tools, and executor.

It deliberately lives outside the service implementations so the Agent Adapter
can reference it without importing Workspace or Execution.
"""

from __future__ import annotations

import threading


class CancelToken:
    """Thread-safe cancellation flag with a reason (user/timeout/budget)."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._reason = "cancelled"
        self._lock = threading.Lock()

    def cancel(self, reason: str = "cancelled") -> None:
        with self._lock:
            if not self._event.is_set():
                self._reason = reason
                self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason
