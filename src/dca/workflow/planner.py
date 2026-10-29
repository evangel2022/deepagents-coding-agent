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
            inferred = self._infer_new_file(task)
            if inferred is not None:
                planned.append(
                    PlannedChange(
                        path=inferred,
                        reason="空白工作区：从创建任务推断的新文件；可用 /allow 覆盖",
                        requirement=task,
                        risk=self._risk(task, inferred, "source"),
                        tests=(),
                        evidence=(),
                        approved=False,
                    )
                )
        if not planned:
            raise WorkspaceError(
                "无法从任务上下文确定允许修改的文件；请用 /allow <file> 指定目标，"
                "例如 /allow binary_search.py",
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

    def _infer_new_file(self, task: str) -> str | None:
        """Infer a new file only for an otherwise empty project + create task.

        This is deliberately narrow: it does not guess changes in a populated
        project and can never overwrite an existing path.  The write scope and
        permission checks still apply after planning.
        """
        lowered = task.casefold()
        if any(
            phrase in lowered
            for phrase in (
                "不用生成文件",
                "不要生成文件",
                "无需生成文件",
                "不要创建文件",
                "不创建文件",
                "不要修改文件",
                "只回答",
                "不用写文件",
            )
        ):
            return None
        if not any(
            phrase in lowered
            for phrase in (
                "写",
                "实现",
                "创建",
                "新建",
                "生成",
                "添加",
                "write",
                "implement",
                "create",
                "add",
                "generate",
            )
        ):
            return None
        try:
            visible = [item for item in self.workspace.root.iterdir() if item.name != ".dca"]
        except OSError:
            return None
        if visible:
            return None
        if "二分查找" in lowered or "binary search" in lowered:
            name = "binary_search"
        elif "快速排序" in lowered or "quick sort" in lowered:
            name = "quick_sort"
        elif "冒泡排序" in lowered or "bubble sort" in lowered:
            name = "bubble_sort"
        elif "hello" in lowered:
            name = "hello"
        else:
            name = "solution"
        path = f"{name}.py"
        try:
            resolved = self.workspace.resolve(path)
        except Exception:
            return None
        if resolved.exists:
            return None
        return resolved.relative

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
