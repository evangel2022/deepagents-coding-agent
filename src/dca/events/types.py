"""UTC event envelope with a session-local monotonic sequence number."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp with millisecond precision."""

    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Event:
    """One observable state change.

    ``payload`` is redacted by the bus before it is recorded or delivered.
    """

    seq: int
    ts: str
    session_id: str
    type: str
    payload: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: f"e-{uuid4().hex}")
    turn_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "event_id": self.event_id,
            "ts": self.ts,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "type": self.type,
            "payload": self.payload,
        }
