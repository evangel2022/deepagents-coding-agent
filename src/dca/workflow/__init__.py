"""Code-change planning, scope, review, verification, repair, and reports."""

from dca.workflow.changeset import ChangeSetManager
from dca.workflow.models import (
    ChangeSet,
    EvidenceRef,
    ExecutionReport,
    FileChange,
    PlannedChange,
    RepairAttempt,
    RepairRun,
    ReviewFinding,
    ReviewResult,
    ReviewSeverity,
    RiskLevel,
    TaskPlan,
    VerificationCommand,
    VerificationResult,
    VerificationStatus,
    WorkflowProgress,
    WorkflowStage,
    WorkflowStatus,
)
from dca.workflow.planner import EvidenceCollector, TaskPlanner
from dca.workflow.repair import RepairController
from dca.workflow.reviewer import DiffReviewer
from dca.workflow.runner import AgentRunner, SessionAgentRunner
from dca.workflow.service import CodeChangeWorkflow, WorkflowOptions
from dca.workflow.verification import (
    VerificationRunner,
    commands_from_argv,
    discover_verification_commands,
)

__all__ = [
    "AgentRunner",
    "ChangeSet",
    "ChangeSetManager",
    "CodeChangeWorkflow",
    "DiffReviewer",
    "EvidenceCollector",
    "EvidenceRef",
    "ExecutionReport",
    "FileChange",
    "PlannedChange",
    "RepairAttempt",
    "RepairController",
    "RepairRun",
    "ReviewFinding",
    "ReviewResult",
    "ReviewSeverity",
    "RiskLevel",
    "SessionAgentRunner",
    "TaskPlan",
    "TaskPlanner",
    "VerificationCommand",
    "VerificationResult",
    "VerificationRunner",
    "VerificationStatus",
    "WorkflowOptions",
    "WorkflowProgress",
    "WorkflowStage",
    "WorkflowStatus",
    "commands_from_argv",
    "discover_verification_commands",
]
