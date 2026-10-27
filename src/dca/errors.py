"""Structured error types shared across DCA modules.

The public error model follows ``DEVELOPMENT.md`` §5.2.  Tools never leak
exceptions to the model/framework: they translate these errors into structured
``dict`` results.  Services raise them.
"""

from __future__ import annotations

from typing import Any

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_POLICY = 3
EXIT_FAILURE = 4
EXIT_CANCELLED = 130


class DcaError(Exception):
    """Base class for all DCA errors with machine-readable fields."""

    error_type = "internal_error"
    retriable = False

    def __init__(
        self,
        message: str,
        *,
        error_type: str | None = None,
        retriable: bool | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if error_type is not None:
            self.error_type = error_type
        if retriable is not None:
            self.retriable = retriable
        self.detail: dict[str, Any] = detail or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_type": self.error_type,
            "message": self.message,
            "retriable": self.retriable,
            "detail": self.detail,
        }


class UsageError(DcaError):
    """Invalid CLI input or configuration (exit code 2)."""

    error_type = "usage_error"


class PolicyDenied(DcaError):
    """A policy or path decision refused an operation (exit code 3)."""

    error_type = "policy_denied"

    def __init__(
        self,
        message: str,
        *,
        reason: str = "denied",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, error_type="policy_denied", detail=detail)
        self.reason = reason


class WorkspaceError(DcaError):
    """A filesystem operation failed for a non-policy reason."""

    error_type = "workspace_error"


class ExecutionError(DcaError):
    """A process could not be started or managed."""

    error_type = "execution_error"


class AgentError(DcaError):
    """The agent framework or model invocation failed."""

    error_type = "agent_error"


class BudgetExhausted(DcaError):
    """The session exceeded its step/time budget."""

    error_type = "budget_exhausted"


class InternalError(DcaError):
    """An invariant was violated (a defect, not user error)."""

    error_type = "internal_error"


class CancelledError(DcaError):
    """The operation was cancelled by the user or a watchdog."""

    error_type = "cancelled"
