"""Application-level Session/Turn service and workspace/policy validation."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dca.config import SecurityLevel
from dca.errors import PolicyChangedError, WorkspaceMismatch
from dca.persistence.models import (
    ApprovalRecord,
    SessionRecord,
    TurnRecord,
    TurnStatus,
)
from dca.persistence.store import SessionStore, new_id
from dca.services.policy import Policy
from dca.services.workspace import WorkspaceService


def open_workspace(root: str | Path) -> WorkspaceService:
    """Session-layer factory so the CLI does not import services.workspace."""

    return WorkspaceService(root)


@dataclass(frozen=True)
class LoadedSession:
    session: SessionRecord
    workspace: WorkspaceService
    policy_sha256: str


class SessionService:
    def __init__(self, workspace_root: str | Path, *, db_path: Path | None = None) -> None:
        self.workspace_root = Path(workspace_root).resolve(strict=True)
        self.workspace = WorkspaceService(self.workspace_root)
        self.store = SessionStore(self.workspace_root, db_path=db_path)

    @property
    def state_path(self) -> Path:
        return self.store.db_path

    def policy_sha256(self) -> str:
        path = self.workspace.root / ".dca" / "policy.toml"
        if not path.exists():
            return hashlib.sha256(b"<dca-default-policy>").hexdigest()
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def create_session(
        self,
        *,
        model_label: str,
        security_level: SecurityLevel = SecurityLevel.L1,
        config_snapshot: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> SessionRecord:
        return self.store.create_session(
            workspace_root=self.workspace.root,
            real_workspace_root=self.workspace.root,
            security_level=security_level.value,
            model_label=model_label,
            policy_sha256=self.policy_sha256(),
            config_snapshot=config_snapshot or {},
            request_id=request_id,
        )

    def get_session(self, session_id: str) -> SessionRecord:
        return self.store.get_session(session_id)

    def list_sessions(self, *, limit: int = 50) -> list[SessionRecord]:
        return self.store.list_sessions(limit=limit)

    def load_session(self, session_id: str, *, accept_policy_change: bool = False) -> LoadedSession:
        record = self.store.get_session(session_id)
        try:
            workspace = WorkspaceService(record.workspace_root)
        except Exception as exc:
            raise WorkspaceMismatch(
                f"Session 工作区不可用: {record.workspace_root}: {exc}",
                detail={"session_id": session_id, "workspace_root": record.workspace_root},
            ) from exc
        if os.path.normcase(str(workspace.root)) != os.path.normcase(record.real_workspace_root):
            raise WorkspaceMismatch(
                "Session 工作区真实路径已变化，拒绝恢复",
                detail={
                    "session_id": session_id,
                    "expected": record.real_workspace_root,
                    "actual": str(workspace.root),
                },
            )
        # Parse the current policy before comparing.  A broken policy must fail
        # closed instead of silently falling back to a more permissive default.
        Policy.load(workspace.root)
        current_hash = self.policy_sha256()
        if current_hash != record.policy_sha256 and not accept_policy_change:
            raise PolicyChangedError(
                "策略文件自 Session 创建后发生变化；拒绝在未确认的情况下恢复",
                detail={
                    "session_id": session_id,
                    "recorded_policy_sha256": record.policy_sha256,
                    "current_policy_sha256": current_hash,
                },
            )
        return LoadedSession(session=record, workspace=workspace, policy_sha256=current_hash)

    def create_turn(
        self, session_id: str, *, task: str, request_id: str | None = None
    ) -> TurnRecord:
        return self.store.create_turn(session_id, task=task, request_id=request_id)

    def get_turn(self, turn_id: str) -> TurnRecord:
        return self.store.get_turn(turn_id)

    def get_session_by_turn(self, turn_id: str) -> SessionRecord:
        return self.store.get_session_by_turn(turn_id)

    def list_turns(self, session_id: str) -> list[TurnRecord]:
        return self.store.list_turns(session_id)

    def transition(
        self,
        turn_id: str,
        target: TurnStatus,
        *,
        error_type: str | None = None,
        error_message: str | None = None,
        error_detail: dict[str, Any] | None = None,
    ) -> TurnRecord:
        return self.store.transition_turn(
            turn_id,
            target,
            error_type=error_type,
            error_message=error_message,
            error_detail=error_detail,
        )

    def set_checkpoint(
        self,
        turn_id: str,
        *,
        thread_id: str,
        checkpoint_id: str | None,
        checkpoint_ns: str | None,
        path: Path,
        version: dict[str, Any],
    ) -> TurnRecord:
        return self.store.set_checkpoint(
            turn_id,
            thread_id=thread_id,
            checkpoint_id=checkpoint_id,
            checkpoint_ns=checkpoint_ns,
            path=path,
            version=version,
        )

    def recover_session(self, session_id: str) -> list[TurnRecord]:
        # Recovery must never act on a Session whose workspace or policy no
        # longer matches the recorded snapshot.
        self.load_session(session_id)
        return self.store.recover_session(session_id)

    def request_cancel(self, turn_id: str, reason: str = "user") -> TurnRecord:
        return self.store.request_cancel(turn_id, reason)

    def acquire_turn_lease(
        self, turn_id: str, *, owner: str | None = None, lease_s: int = 60
    ) -> str:
        return self.store.acquire_turn_lease(
            turn_id, owner=owner or f"pid-{os.getpid()}-{new_id('lease')}", lease_s=lease_s
        )

    def release_turn_lease(self, turn_id: str, owner: str) -> None:
        self.store.release_turn_lease(turn_id, owner=owner)

    def record_approval(self, **kwargs: Any) -> ApprovalRecord:
        return self.store.record_approval(**kwargs)

    def resolve_approval(self, approval_id: str, **kwargs: Any) -> ApprovalRecord:
        return self.store.resolve_approval(approval_id, **kwargs)

    def list_approvals(self, turn_id: str) -> list[ApprovalRecord]:
        return self.store.list_approvals(turn_id)

    def close(self) -> None:
        self.store.close()
