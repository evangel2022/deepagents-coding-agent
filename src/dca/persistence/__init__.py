"""Pure persistence primitives: records, SQLite store, checkpoint references.

SessionService lives in ``dca.session.service`` because it validates workspace
and policy; keeping it out of this package preserves AGENTS.md R5
(Persistence does not reverse-call business modules).
"""

from dca.persistence.checkpoint import CheckpointRef, CheckpointStore
from dca.persistence.models import (
    ApprovalRecord,
    ApprovalStatus,
    SessionRecord,
    SessionStatus,
    TurnRecord,
    TurnStatus,
    validate_transition,
)
from dca.persistence.store import SessionStore

__all__ = [
    "ApprovalRecord",
    "ApprovalStatus",
    "CheckpointRef",
    "CheckpointStore",
    "SessionRecord",
    "SessionStatus",
    "SessionStore",
    "TurnRecord",
    "TurnStatus",
    "validate_transition",
]
