from __future__ import annotations

import json
from pathlib import Path

from dca.events import Event, EventBus, JsonlRecorder, redact, redact_text


def test_events_have_monotonic_sequence() -> None:
    bus = EventBus("s-test")
    first = bus.emit("a", {"x": 1})
    second = bus.emit("b", {"x": 2})
    assert (first.seq, second.seq) == (1, 2)
    assert first.ts.endswith("Z")
    assert first.session_id == "s-test"


def test_redaction_masks_secret_keys_and_text() -> None:
    payload = {
        "AWS_SECRET_ACCESS_KEY": "abc123",
        "max_tokens": 100,
        "headers": {"Authorization": "Bearer supersecret"},
        "text": "api_key=sk-abcdefgh12345",
    }
    result = redact(payload)
    assert result["AWS_SECRET_ACCESS_KEY"] == "***"
    assert result["max_tokens"] == 100
    assert result["headers"]["Authorization"] == "***"
    assert "supersecret" not in json.dumps(result)
    assert "sk-abcdefgh12345" not in json.dumps(result)
    assert redact_text("token=abc") == "token=***"


def test_jsonl_recorder_writes_redacted_valid_json(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    recorder = JsonlRecorder(path)
    bus = EventBus("s-test", recorder)
    bus.emit("tool.finished", {"api_key": "secret-value", "ok": True})
    bus.close()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["payload"]["api_key"] == "***"
    assert "secret-value" not in lines[0]


def test_audit_omits_full_diff_but_live_event_keeps_it(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    recorder = JsonlRecorder(path)
    bus = EventBus("s-test", recorder)
    live = []
    bus.subscribe(live.append)
    diff = "-secret\n+public"
    bus.emit("workspace.diff", {"path": "a.txt", "diff": diff})
    bus.close()
    assert live[0].payload["diff"] == diff
    recorded = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert "diff" not in recorded["payload"]
    assert recorded["payload"]["diff_chars"] == len(diff)
    assert recorded["payload"]["diff_recorded"] is False
    assert "secret" not in path.read_text(encoding="utf-8")


def test_subscriber_exception_is_isolated() -> None:
    bus = EventBus("s-test")
    seen: list[str] = []

    def broken(event: Event) -> None:
        raise RuntimeError("renderer died")

    def healthy(event: Event) -> None:
        seen.append(event.type)

    bus.subscribe(broken)
    bus.subscribe(healthy)
    bus.emit("session.started", {})
    bus.emit("session.completed", {})
    assert seen == ["session.started", "session.completed"]
    assert len(bus.subscriber_errors) == 1


class BrokenRecorder:
    path = None

    def append(self, event: Event) -> None:
        raise OSError("disk full")

    def close(self) -> None:
        return None


def test_recorder_failure_degrades_audit() -> None:
    bus = EventBus("s-test", BrokenRecorder())
    bus.emit("session.started", {})
    assert bus.audit_degraded is True
    assert any(event.type == "audit.degraded" for event in bus.events)
