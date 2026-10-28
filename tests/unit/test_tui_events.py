from __future__ import annotations

from dca.events import Event
from dca.tui.events import TuiEventKind, TuiEventSink
from dca.workflow import WorkflowProgress, WorkflowStage


def _event(event_type: str, payload: dict, turn_id: str = "t1") -> Event:
    return Event(
        seq=1,
        ts="2026-10-28T00:00:00+00:00",
        session_id="s1",
        type=event_type,
        payload=payload,
        turn_id=turn_id,
    )


def test_tui_event_mapping_tool_failure_and_final_message() -> None:
    seen = []
    sink = TuiEventSink(seen.append)
    sink.on_dca_event(
        _event(
            "tool.failed",
            {"tool": "edit_file", "error_type": "stale_hash", "message": "stale content"},
        )
    )
    sink.on_dca_event(_event("session.completed", {"final_message": "done", "steps": 3}))
    assert [event.kind for event in seen] == [
        TuiEventKind.TOOL_FAILED,
        TuiEventKind.ASSISTANT_MESSAGE,
        TuiEventKind.TURN_COMPLETED,
    ]
    assert "stale content" in seen[0].text
    assert seen[1].text == "done"


def test_tui_event_mapping_diff_and_cancel() -> None:
    seen = []
    sink = TuiEventSink(seen.append)
    sink.on_dca_event(
        _event(
            "workspace.diff",
            {"path": "calc.py", "diff": "+fixed", "added_lines": 1, "removed_lines": 1},
        )
    )
    sink.on_dca_event(_event("session.cancelled", {"reason": "user"}))
    assert sink.last_diffs[0]["path"] == "calc.py"
    assert seen[0].kind is TuiEventKind.DIFF
    assert seen[-1].kind is TuiEventKind.TURN_CANCELLED


def test_tui_event_mapping_progress_is_real_stage() -> None:
    seen = []
    sink = TuiEventSink(seen.append)
    sink.on_workflow_progress(
        WorkflowProgress(WorkflowStage.VERIFYING, "running verification", {"commands": 1})
    )
    assert seen[0].kind is TuiEventKind.STATUS
    assert seen[0].details["state"] == "verifying"
    assert seen[0].details["commands"] == 1
