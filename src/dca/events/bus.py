"""Single-session event bus.

EventSystem never calls back into business modules.  Subscribers are renderers
and audit collectors; a broken subscriber is isolated and removed so it cannot
break the run (``ARCHITECTURE.md`` §3.7).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from dca.events.recorder import EventRecorder, NullRecorder
from dca.events.redact import redact
from dca.events.types import Event, utc_now_iso

Subscriber = Callable[[Event], None]


class EventBus:
    def __init__(
        self,
        session_id: str,
        recorder: EventRecorder | None = None,
        *,
        turn_id: str = "",
        start_seq: int = 0,
    ) -> None:
        self.session_id = session_id
        self.turn_id = turn_id
        self._recorder: EventRecorder = recorder or NullRecorder()
        self._lock = threading.RLock()
        self._seq = start_seq
        self._events: list[Event] = []
        self._subscribers: list[Subscriber] = []
        self._subscriber_errors: list[str] = []
        self.audit_degraded = False
        self.audit_degraded_reason: str | None = None

    @property
    def events(self) -> tuple[Event, ...]:
        with self._lock:
            return tuple(self._events)

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    @property
    def recorder_path(self) -> Path | None:
        return self._recorder.path

    @property
    def subscriber_errors(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._subscriber_errors)

    def subscribe(self, subscriber: Subscriber) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(subscriber)

        def unsubscribe() -> None:
            with self._lock:
                if subscriber in self._subscribers:
                    self._subscribers.remove(subscriber)

        return unsubscribe

    def emit(self, event_type: str, payload: dict[str, Any] | None = None) -> Event:
        with self._lock:
            self._seq += 1
            event = Event(
                seq=self._seq,
                ts=utc_now_iso(),
                session_id=self.session_id,
                turn_id=self.turn_id,
                type=event_type,
                payload=redact(payload or {}),
            )
            self._events.append(event)
            recorder_failure: Exception | None = None
            try:
                self._recorder.append(_audit_event(event))
            except Exception as exc:  # noqa: BLE001 - recorder failure must not break the run
                recorder_failure = exc
                self._disable_recorder(exc)
            subscribers = tuple(self._subscribers)

        self._deliver(event, subscribers)

        if recorder_failure is not None:
            # Emit after the original event so ordering stays intuitive.
            self.emit(
                "audit.degraded",
                {
                    "reason": str(recorder_failure),
                    "recorder_path": str(self._recorder.path)
                    if self._recorder.path is not None
                    else None,
                },
            )
        return event

    def _disable_recorder(self, exc: Exception) -> None:
        self.audit_degraded = True
        self.audit_degraded_reason = str(exc)
        self._recorder = NullRecorder()

    def _deliver(self, event: Event, subscribers: tuple[Subscriber, ...]) -> None:
        for subscriber in subscribers:
            try:
                subscriber(event)
            except Exception as exc:  # noqa: BLE001 - isolate faulty subscribers
                with self._lock:
                    self._subscriber_errors.append(
                        f"{getattr(subscriber, '__name__', repr(subscriber))}: {exc}"
                    )
                    if subscriber in self._subscribers:
                        self._subscribers.remove(subscriber)

    def close(self) -> None:
        with self._lock:
            try:
                self._recorder.close()
            except Exception:  # noqa: BLE001 - closing the audit log must not mask the result
                self.audit_degraded = True


def _audit_event(event: Event) -> Event:
    """Keep full diffs in the live event stream, but not in the audit file.

    The CLI needs the diff to show the user; the JSONL audit only needs a
    content-free summary.  ``SECURITY.md`` forbids putting whole file contents
    into logs by default.
    """

    if "diff" not in event.payload:
        return event
    payload = dict(event.payload)
    diff = str(payload.pop("diff", ""))
    payload["diff_chars"] = len(diff)
    payload["diff_recorded"] = False
    return replace(event, payload=payload)
