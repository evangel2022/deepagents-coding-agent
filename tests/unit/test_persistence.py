from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import TypedDict

import pytest
from langgraph.graph import END, START, StateGraph

from dca.errors import (
    CheckpointCorruptError,
    CheckpointIncompatibleError,
    CheckpointMissingError,
    IllegalTransition,
    PolicyChangedError,
    RecoveryConflict,
    WorkspaceMismatch,
)
from dca.persistence import (
    ApprovalStatus,
    CheckpointStore,
    SessionStatus,
    TurnStatus,
)
from dca.session import SessionService


def test_session_create_load_list_and_workspace_validation(tmp_path: Path) -> None:
    service = SessionService(tmp_path)
    session = service.create_session(
        model_label="test:model",
        config_snapshot={"max_steps": 3},
        request_id="req-1",
    )
    assert session.status is SessionStatus.ACTIVE
    assert session.workspace_root == str(tmp_path.resolve())
    assert service.get_session(session.session_id).session_id == session.session_id
    assert [item.session_id for item in service.list_sessions()] == [session.session_id]

    loaded = service.load_session(session.session_id)
    assert loaded.workspace.root == tmp_path.resolve()

    # Same request ID is idempotent.
    again = service.create_session(model_label="other", request_id="req-1")
    assert again.session_id == session.session_id


def test_session_workspace_mismatch(tmp_path: Path) -> None:
    service = SessionService(tmp_path)
    session = service.create_session(model_label="test:model", request_id="req-ws")
    moved = tmp_path / "moved"
    moved.mkdir()
    # Simulate a database record pointing to a workspace that no longer has the
    # same real path.  We do this only through the store's own database.
    db = sqlite3.connect(service.state_path)
    db.execute(
        "UPDATE sessions SET real_workspace_root = ? WHERE session_id = ?",
        (str(moved.resolve()), session.session_id),
    )
    db.commit()
    db.close()
    with pytest.raises(WorkspaceMismatch):
        service.load_session(session.session_id)


def test_session_policy_change_requires_explicit_acceptance(tmp_path: Path) -> None:
    service = SessionService(tmp_path)
    session = service.create_session(model_label="test:model", request_id="req-policy")
    policy = tmp_path / ".dca" / "policy.toml"
    policy.write_text("[exec]\nallow_commands = []\n", encoding="utf-8")
    with pytest.raises(PolicyChangedError):
        service.load_session(session.session_id)
    loaded = service.load_session(session.session_id, accept_policy_change=True)
    assert loaded.session.session_id == session.session_id


def test_turn_transitions_and_terminal_immutability(tmp_path: Path) -> None:
    service = SessionService(tmp_path)
    session = service.create_session(model_label="test:model", request_id="req-turn")
    turn = service.create_turn(session.session_id, task="do it", request_id="turn-1")
    assert turn.status is TurnStatus.QUEUED
    assert service.transition(turn.turn_id, TurnStatus.RUNNING).started_at is not None
    assert service.transition(turn.turn_id, TurnStatus.COMPLETED).finished_at is not None
    with pytest.raises(IllegalTransition):
        service.transition(turn.turn_id, TurnStatus.RUNNING)
    with pytest.raises(IllegalTransition):
        service.transition(turn.turn_id, TurnStatus.CANCELLED)


def test_duplicate_turn_request_is_idempotent(tmp_path: Path) -> None:
    service = SessionService(tmp_path)
    session = service.create_session(model_label="test:model", request_id="req-dup-s")
    first = service.create_turn(session.session_id, task="a", request_id="turn-dup")
    second = service.create_turn(session.session_id, task="b", request_id="turn-dup")
    assert first.turn_id == second.turn_id
    assert first.task == "a"


def test_session_and_turn_survive_service_restart(tmp_path: Path) -> None:
    first = SessionService(tmp_path)
    session = first.create_session(model_label="test:model", request_id="restart-s")
    turn = first.create_turn(session.session_id, task="restart", request_id="restart-t")
    first.transition(turn.turn_id, TurnStatus.RUNNING)
    first.transition(turn.turn_id, TurnStatus.COMPLETED)

    second = SessionService(tmp_path)
    loaded = second.load_session(session.session_id)
    assert loaded.session.session_id == session.session_id
    assert second.get_turn(turn.turn_id).status is TurnStatus.COMPLETED
    assert second.list_turns(session.session_id)[0].task == "restart"


def test_concurrent_duplicate_turn_request_creates_one_turn(tmp_path: Path) -> None:
    service = SessionService(tmp_path)
    session = service.create_session(model_label="test:model", request_id="concurrent-s")
    ids: list[str] = []
    errors: list[BaseException] = []

    def create() -> None:
        try:
            ids.append(
                service.create_turn(session.session_id, task="same", request_id="same-turn").turn_id
            )
        except BaseException as exc:  # noqa: BLE001 - preserve failures for assertion
            errors.append(exc)

    threads = [threading.Thread(target=create) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert len(set(ids)) == 1
    assert len(service.list_turns(session.session_id)) == 1


def test_concurrent_recovery_only_one_marks_turn(tmp_path: Path) -> None:
    service = SessionService(tmp_path)
    session = service.create_session(model_label="test:model", request_id="recover-concurrent-s")
    turn = service.create_turn(session.session_id, task="a", request_id="recover-concurrent-t")
    service.transition(turn.turn_id, TurnStatus.RUNNING)
    results: list[int] = []

    def recover() -> None:
        results.append(len(service.recover_session(session.session_id)))

    threads = [threading.Thread(target=recover) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [0, 1]


def test_approval_persistence_and_expiry(tmp_path: Path) -> None:
    service = SessionService(tmp_path)
    session = service.create_session(model_label="test:model", request_id="req-ap-s")
    turn = service.create_turn(session.session_id, task="a", request_id="turn-ap")
    service.transition(turn.turn_id, TurnStatus.RUNNING)
    approval = service.record_approval(
        approval_id="ap-1",
        session_id=session.session_id,
        turn_id=turn.turn_id,
        tool_call_id="call-1",
        tool="run_command",
        args_hash="hash",
        args_summary={"argv": ["echo", "hi"]},
        risk="high",
    )
    assert approval.status is ApprovalStatus.PENDING
    resolved = service.resolve_approval(
        "ap-1", status=ApprovalStatus.DENIED, source="user", reason="no"
    )
    assert resolved.status is ApprovalStatus.DENIED
    assert service.list_approvals(turn.turn_id)[0].reason == "no"


def test_recovery_marks_active_turns_interrupted_and_expires_approvals(tmp_path: Path) -> None:
    service = SessionService(tmp_path)
    session = service.create_session(model_label="test:model", request_id="req-rec-s")
    turn = service.create_turn(session.session_id, task="a", request_id="turn-rec")
    service.transition(turn.turn_id, TurnStatus.RUNNING)
    service.record_approval(
        approval_id="ap-rec",
        session_id=session.session_id,
        turn_id=turn.turn_id,
        tool_call_id="call-rec",
        tool="edit_file",
        args_hash="hash",
        args_summary={"path": "a.txt"},
        risk="medium",
    )
    recovered = service.recover_session(session.session_id)
    assert recovered[0].status is TurnStatus.INTERRUPTED
    assert recovered[0].error_type == "process_restart"
    approval = service.list_approvals(turn.turn_id)[0]
    assert approval.status is ApprovalStatus.EXPIRED
    assert approval.source == "recovery"


def test_recovery_is_idempotent(tmp_path: Path) -> None:
    service = SessionService(tmp_path)
    session = service.create_session(model_label="test:model", request_id="req-rec2-s")
    turn = service.create_turn(session.session_id, task="a", request_id="turn-rec2")
    service.transition(turn.turn_id, TurnStatus.RUNNING)
    first = service.recover_session(session.session_id)
    second = service.recover_session(session.session_id)
    assert len(first) == 1
    assert second == []
    assert service.get_turn(turn.turn_id).status is TurnStatus.INTERRUPTED


def test_turn_lease_prevents_concurrent_recovery(tmp_path: Path) -> None:
    service = SessionService(tmp_path)
    session = service.create_session(model_label="test:model", request_id="req-lease-s")
    turn = service.create_turn(session.session_id, task="a", request_id="turn-lease")
    service.acquire_turn_lease(turn.turn_id, owner="owner-a")
    with pytest.raises(RecoveryConflict):
        service.acquire_turn_lease(turn.turn_id, owner="owner-b")
    service.release_turn_lease(turn.turn_id, owner="owner-a")
    service.acquire_turn_lease(turn.turn_id, owner="owner-b")


class _State(TypedDict):
    value: int


def _checkpoint_graph(saver):
    graph = StateGraph(_State)
    graph.add_node("inc", lambda state: {"value": state["value"] + 1})
    graph.add_edge(START, "inc")
    graph.add_edge("inc", END)
    return graph.compile(checkpointer=saver)


def test_checkpoint_save_load_and_version(tmp_path: Path) -> None:
    path = tmp_path / "checkpoints.sqlite"
    store = CheckpointStore(path)
    graph = _checkpoint_graph(store.saver)
    config = {"configurable": {"thread_id": "turn-1"}}
    graph.invoke({"value": 0}, config=config)
    ref = store.validate("turn-1")
    assert ref.checkpoint_id
    assert ref.version["dca_checkpoint_format"] == 1
    with pytest.raises(CheckpointIncompatibleError):
        store.validate(
            "turn-1",
            expected_version={**ref.version, "langgraph_checkpoint": "0.0.0"},
        )
    store.close()


def test_checkpoint_missing_and_corrupt(tmp_path: Path) -> None:
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(CheckpointMissingError):
        CheckpointStore(missing, require_existing=True)

    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"not a sqlite database")
    with pytest.raises(CheckpointCorruptError):
        CheckpointStore(corrupt)

    path = tmp_path / "empty.sqlite"
    store = CheckpointStore(path)
    with pytest.raises(CheckpointMissingError):
        store.validate("no-such-thread")
    store.close()
