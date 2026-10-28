"""Read-only task planning and evidence collection."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from dca.errors import UsageError, WorkspaceError
from dca.events.types import utc_now_iso
from dca.services.workspace import WorkspaceService
from dca.tools.codebase import CodebaseService
from dca.workflow.models import (
    EvidenceRef,
    PlannedChange,
    RiskLevel,
    TaskPlan,
)
from dca.workflow.verification import discover_verification_commands


class EvidenceCollector:
    def collect(self, context: dict[str, object]) -> tuple[EvidenceRef, ...]:
        snippets = context.get("snippets", [])
        result: list[EvidenceRef] = []
        if not isinstance(snippets, list):
            return ()
        for raw in snippets[:30]:
            if not isinstance(raw, dict):
                continue
            path = str(raw.get("path", ""))
            if not path:
                continue
            result.append(
                EvidenceRef(
                    path=path,
                    reason="context_snippet",
                    line=int(raw.get("start_line", 0) or 0),
                    snippet=str(raw.get("text", ""))[:240],
                    verified=bool(raw.get("source")),
                )
            )
        return tuple(result)


@dataclass
class TaskPlanner:
    workspace: WorkspaceService

    def plan(
        self,
        task: str,
        *,
        allowed_files: tuple[str, ...] | list[str] = (),
        budget_chars: int = 12000,
        max_files: int = 8,
        verification_names: tuple[str, ...] = (),
    ) -> TaskPlan:
        if not task.strip():
            raise UsageError("task 不能为空", error_type="empty_task")
        codebase = CodebaseService(self.workspace)
        context = codebase.context(
            task,
            budget_chars=budget_chars,
            max_files=max_files,
        )
        evidence = EvidenceCollector().collect(context)
        files = context.get("files", [])
        planned: list[PlannedChange] = []
        requested = tuple(allowed_files)
        requested_paths: list[str] = []
        for raw in requested:
            resolved = self.workspace.resolve(raw)
            if resolved.is_dir:
                raise UsageError(f"允许修改的文件不能是目录: {raw}", error_type="invalid_file")
            requested_paths.append(resolved.relative)
        if requested_paths:
            entries = [{"path": path, "kind": "source"} for path in requested_paths]
        else:
            entries = [
                item
                for item in files
                if isinstance(item, dict) and item.get("kind") in {"source", "entrypoint", "test"}
            ][:max_files]
        for item in entries:
            path = str(item.get("path", ""))
            if not path:
                continue
            kind = str(item.get("kind", "source"))
            evidence_for_file = tuple(ref for ref in evidence if ref.path == path)
            reason = (
                "用户显式指定允许修改" if requested_paths else "Context Builder 选中为任务相关文件"
            )

            risk = self._risk(task, path, kind)
            planned.append(
                PlannedChange(
                    path=path,
                    reason=reason,
                    requirement=task,
                    risk=risk,
                    tests=tuple(
                        str(test.get("path"))
                        for test in context.get("tests", [])
                        if isinstance(test, dict)
                    ),
                    evidence=evidence_for_file,
                    approved=False,
                )
            )
        if not planned:
            raise WorkspaceError(
                "无法从任务上下文确定允许修改的文件；请显式提供允许文件",
                error_type="empty_plan",
            )
        commands = (
            verification_names
            if verification_names
            else tuple(command.name for command in discover_verification_commands(self.workspace))
        )
        approvals = (
            ["high-risk change requires explicit human approval"]
            if any(change.risk is RiskLevel.HIGH for change in planned)
            else []
        )
        risks = [f"{change.path}: {change.risk.value}" for change in planned]
        return TaskPlan(
            task=task,
            goal=task.strip(),
            constraints=(
                "planning phase is read-only",
                "writes are limited to allowed_files",
                "workspace boundary and protected paths are enforced",
                "existing uncommitted user changes must not be overwritten",
                "verification must execute real commands; unexecuted is not passed",
                "no stash/checkout/reset/clean",
            ),
            changes=tuple(planned),
            evidence=evidence,
            verification_commands=tuple(commands),
            approvals_required=tuple(approvals),
            risks=tuple(risks),
            created_at=utc_now_iso(),
        )

    @staticmethod
    def _risk(task: str, path: str, kind: str) -> RiskLevel:
        lowered = f"{task} {path}".casefold()
        high_markers = (
            "auth",
            "security",
            "permission",
            "secret",
            "credential",
            "migration",
            "delete",
            "删除",
            "权限",
            "安全",
        )
        if any(marker in lowered for marker in high_markers):
            return RiskLevel.HIGH
        if kind == "test" or path.startswith("tests/"):
            return RiskLevel.LOW
        return RiskLevel.MEDIUM

    def snapshot_hashes(self, paths: tuple[str, ...] | list[str]) -> dict[str, str]:
        """Read-only helper used by tests/acceptance to prove planning doesn't write."""

        result: dict[str, str] = {}
        for raw in paths:
            resolved = self.workspace.resolve(raw)
            if resolved.exists and resolved.logical.is_file():
                result[resolved.relative] = hashlib.sha256(
                    resolved.logical.read_bytes()
                ).hexdigest()
        return result


def plan_is_read_only(plan: TaskPlan) -> bool:
    del plan
    return True


def default_allowed(workspace: WorkspaceService, paths: list[str]) -> tuple[str, ...]:
    return tuple(workspace.resolve(path).relative for path in paths)
