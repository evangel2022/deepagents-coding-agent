"""Controlled multi-agent task decomposition and scheduling."""

from dca.multiagent.models import (
    AgentRole,
    MultiAgentConfig,
    MultiAgentError,
    MultiAgentRun,
    SubTask,
    SubTaskEvent,
    SubTaskResult,
    SubTaskStatus,
    TaskConflictError,
    TaskDependencyError,
    TaskValidationError,
    validate_tasks,
)
from dca.multiagent.registry import AgentProfile, AgentRegistry, default_registry
from dca.multiagent.resources import (
    ResourceCancelled,
    ResourceEvent,
    ResourceLease,
    ResourceManager,
    ResourceSnapshot,
    ResourceTimeout,
)
from dca.multiagent.state import StatusTransition, TaskStateMachine
from dca.multiagent.store import (
    RecoverySummary,
    TaskEventRecord,
    TaskPlanRecord,
    TaskStore,
    TaskStoreError,
)
from dca.multiagent.worktree import (
    WorktreeError,
    WorktreeInspection,
    WorktreeManager,
    WorktreeProfile,
    WorktreeStatus,
)

__all__ = [
    "AgentProfile",
    "AgentRegistry",
    "AgentRole",
    "MultiAgentConfig",
    "MultiAgentError",
    "MultiAgentRun",
    "RecoverySummary",
    "ResourceCancelled",
    "ResourceEvent",
    "ResourceLease",
    "ResourceManager",
    "ResourceSnapshot",
    "ResourceTimeout",
    "StatusTransition",
    "SubTask",
    "SubTaskEvent",
    "SubTaskResult",
    "SubTaskStatus",
    "TaskConflictError",
    "TaskDependencyError",
    "TaskEventRecord",
    "TaskPlanRecord",
    "TaskStateMachine",
    "TaskStore",
    "TaskStoreError",
    "TaskValidationError",
    "WorktreeError",
    "WorktreeInspection",
    "WorktreeManager",
    "WorktreeProfile",
    "WorktreeStatus",
    "default_registry",
    "validate_tasks",
]
