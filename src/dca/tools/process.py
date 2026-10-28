"""Tool Layer bridge for explicit verification commands.

Workflow code must not call ``ExecutionService`` directly (ARCHITECTURE.md R1).
This tiny bridge keeps the actual subprocess call inside the Tool Layer while
the workflow owns orchestration and reporting.
"""

from __future__ import annotations

from collections.abc import Sequence

from dca.cancel import CancelToken
from dca.errors import UsageError
from dca.services.execution import CommandSpec, ExecResult, ExecutionService
from dca.services.workspace import WorkspaceService


def run_verification_argv(
    workspace: WorkspaceService,
    argv: Sequence[str],
    *,
    timeout_s: float,
    session_id: str = "workflow",
    turn_id: str = "verification",
) -> ExecResult:
    if not argv:
        raise UsageError("验证命令 argv 不能为空", error_type="empty_argv")
    cleaned = tuple(str(item) for item in argv)
    service = ExecutionService(workspace.root)
    return service.run(
        CommandSpec(
            argv=cleaned,
            cwd=workspace.root,
            timeout_s=timeout_s,
            session_id=session_id,
            turn_id=turn_id,
        ),
        CancelToken(),
    )
