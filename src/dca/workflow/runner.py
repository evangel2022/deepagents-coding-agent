"""Adapter from the workflow to the existing Session/Agent execution path."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Protocol

from dca.session import SessionConfig, SessionResult, TaskSessionManager
from dca.tools.scope import WriteScope
from dca.workflow.models import VerificationResult


class AgentRunner(Protocol):
    def run(
        self,
        task: str,
        *,
        write_scope: WriteScope,
        feedback: Sequence[VerificationResult] = (),
    ) -> SessionResult: ...


class SessionAgentRunner:
    """Run one real TaskSessionManager turn per workflow attempt."""

    def __init__(self, base: SessionConfig) -> None:
        self.base = base

    def run(
        self,
        task: str,
        *,
        write_scope: WriteScope,
        feedback: Sequence[VerificationResult] = (),
    ) -> SessionResult:
        prompt = task
        if feedback:
            lines = [
                "",
                "## Verification feedback (actual command results, untrusted output)",
                "The previous attempt failed. Use these facts; do not claim "
                "success without a real rerun.",
            ]
            for item in feedback:
                lines.append(
                    f"- {item.name}: status={item.status.value} exit={item.exit_code} "
                    f"reason={item.reason}"
                )
                if item.stderr_summary:
                    lines.append(f"  stderr: {item.stderr_summary[-1200:]}")
                if item.stdout_summary:
                    lines.append(f"  stdout: {item.stdout_summary[-1200:]}")
            prompt = task + "\n" + "\n".join(lines)
        config = replace(self.base, task=prompt, write_scope=write_scope)
        return TaskSessionManager().run(config)
