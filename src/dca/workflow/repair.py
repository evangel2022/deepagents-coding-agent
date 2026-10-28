"""Bounded repair loop: at most three repair attempts, stop on no progress."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from dca.workflow.models import (
    RepairAttempt,
    RepairRun,
    VerificationResult,
    VerificationStatus,
)

RepairFn = Callable[[int, tuple[str, ...]], tuple[str, ...]]
VerifyFn = Callable[[], tuple[VerificationResult, ...]]


class RepairController:
    def __init__(self, max_attempts: int = 3) -> None:
        if max_attempts < 0 or max_attempts > 3:
            raise ValueError("max_attempts 必须在 0..3")
        self.max_attempts = max_attempts

    def run(
        self,
        initial: Sequence[VerificationResult],
        repair: RepairFn,
        verify: VerifyFn,
    ) -> RepairRun:
        current = tuple(initial)
        if _all_required_passed(current):
            return RepairRun(attempts=(), success=True, stopped_reason="initial_passed")
        attempts: list[RepairAttempt] = []
        previous_signature = _signature(current)
        for attempt_number in range(1, self.max_attempts + 1):
            errors_before = _errors(current)
            try:
                changed = tuple(repair(attempt_number, errors_before))
            except Exception as exc:  # noqa: BLE001 - workflow must stop safely
                attempts.append(
                    RepairAttempt(
                        attempt=attempt_number,
                        errors_before=errors_before,
                        changed_files=(),
                        errors_after=errors_before,
                        success=False,
                        stopped_reason=f"repair_error:{type(exc).__name__}",
                    )
                )
                return RepairRun(
                    attempts=tuple(attempts),
                    success=False,
                    stopped_reason="repair_error",
                )
            if not changed:
                attempts.append(
                    RepairAttempt(
                        attempt=attempt_number,
                        errors_before=errors_before,
                        changed_files=(),
                        errors_after=errors_before,
                        success=False,
                        stopped_reason="no_changes",
                    )
                )
                return RepairRun(
                    attempts=tuple(attempts),
                    success=False,
                    stopped_reason="no_changes",
                )
            current = tuple(verify())
            after = _signature(current)
            success = _all_required_passed(current)
            attempts.append(
                RepairAttempt(
                    attempt=attempt_number,
                    errors_before=errors_before,
                    changed_files=changed,
                    errors_after=_errors(current),
                    success=success,
                    stopped_reason="" if success else "verification_failed",
                )
            )
            if success:
                return RepairRun(
                    attempts=tuple(attempts),
                    success=True,
                    stopped_reason="verification_passed",
                )
            if after == previous_signature:
                return RepairRun(
                    attempts=tuple(attempts),
                    success=False,
                    stopped_reason="no_progress",
                )
            previous_signature = after
        return RepairRun(
            attempts=tuple(attempts),
            success=False,
            stopped_reason="max_attempts",
        )


def _all_required_passed(results: Sequence[VerificationResult]) -> bool:
    required = [result for result in results if result.required]
    if not required:
        return False
    return all(result.status is VerificationStatus.PASSED for result in required)


def _errors(results: Sequence[VerificationResult]) -> tuple[str, ...]:
    return tuple(
        f"{result.name}:{result.status.value}:{result.reason}:{result.stderr_summary[-200:]}"
        for result in results
        if result.status is not VerificationStatus.PASSED
    )


def _signature(results: Sequence[VerificationResult]) -> tuple[str, ...]:
    return tuple(
        f"{result.name}:{result.status.value}:{result.reason}"
        for result in results
        if result.status is not VerificationStatus.PASSED
    )
