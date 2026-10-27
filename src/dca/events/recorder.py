"""Append-only JSONL event recorder.

This is the audit trail.  It is deliberately not a LangGraph checkpoint: a
checkpoint is a state snapshot, an event log is what happened (``adr/001``
D1.4).  A write failure is surfaced to the bus, which degrades the session
rather than silently pretending the audit exists.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol, TextIO

from dca.events.types import Event


class EventRecorder(Protocol):
    path: Path | None

    def append(self, event: Event) -> None: ...

    def close(self) -> None: ...


class NullRecorder:
    """Recorder used when audit persistence is unavailable."""

    path: Path | None = None

    def append(self, event: Event) -> None:
        del event

    def close(self) -> None:
        return None


class JsonlRecorder:
    """Append one JSON object per line, flushing after every event."""

    path: Path

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._handle: TextIO = path.open("a", encoding="utf-8", newline="\n")

    def append(self, event: Event) -> None:
        line = json.dumps(event.to_dict(), ensure_ascii=False, default=str)
        self._handle.write(line + "\n")
        self._handle.flush()

    def close(self) -> None:
        handle = getattr(self, "_handle", None)
        if handle is not None and not handle.closed:
            handle.close()
