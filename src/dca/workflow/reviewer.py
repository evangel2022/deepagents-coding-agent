"""Deterministic review of actual file changes.

The reviewer is intentionally independent of the agent that produced the
changes.  It receives the collected ``ChangeSet`` and the planned ``TaskPlan``;
it does not ask the model whether its own patch is good.
"""

from __future__ import annotations

import re

from dca.events.types import utc_now_iso
from dca.workflow.models import (
    ChangeSet,
    FileChange,
    ReviewFinding,
    ReviewResult,
    ReviewSeverity,
    TaskPlan,
)

_SECRET_RE = re.compile(
    r"(?i)(api[_-]?key|secret|token|password|private[_-]?key)\s*[:=]\s*['\"]?[^\s'\"]{8,}"
)
_DANGEROUS_ADDITIONS = (
    ("shell_true", re.compile(r"\bshell\s*=\s*True\b"), ReviewSeverity.CRITICAL),
    ("eval_exec", re.compile(r"\b(?:eval|exec)\s*\("), ReviewSeverity.HIGH),
    ("os_system", re.compile(r"\bos\.system\s*\("), ReviewSeverity.HIGH),
)
_DEBUG_RE = re.compile(r"\b(?:breakpoint\s*\(|pdb\.set_trace\s*\(|print\s*\()")
_ADDED_LINE_RE = re.compile(r"^\+(?!\+\+)")


class DiffReviewer:
    def review(self, changes: ChangeSet, plan: TaskPlan) -> ReviewResult:
        findings: list[ReviewFinding] = []
        planned = {change.path for change in plan.changes}
        for change in changes.unplanned:
            findings.append(
                ReviewFinding(
                    severity=ReviewSeverity.CRITICAL,
                    rule="outside_change_scope",
                    path=change.path,
                    line=1,
                    message="文件发生修改但不在允许修改范围内",
                    evidence="ChangeSet.unplanned",
                    suggestion="恢复该文件，或先把文件加入计划并重新审批",
                    blocking=True,
                )
            )
        for change in changes.changes:
            if change.path not in planned:
                findings.append(
                    ReviewFinding(
                        severity=ReviewSeverity.HIGH,
                        rule="unplanned_change",
                        path=change.path,
                        line=1,
                        message="文件发生修改但不在 TaskPlan 的预计修改列表",
                        evidence="TaskPlan.changes",
                        suggestion="更新计划并重新评估风险，或撤销该修改",
                        blocking=True,
                    )
                )
            if change.deleted:
                findings.append(
                    ReviewFinding(
                        severity=ReviewSeverity.HIGH,
                        rule="deleted_file",
                        path=change.path,
                        line=1,
                        message="本轮删除了文件；删除操作需要单独确认",
                        evidence="diff: deleted",
                        suggestion="恢复文件或显式批准删除",
                        blocking=True,
                    )
                )
            if change.added_lines + change.removed_lines > 400:
                findings.append(
                    ReviewFinding(
                        severity=ReviewSeverity.MEDIUM,
                        rule="large_diff",
                        path=change.path,
                        line=1,
                        message="单文件 Diff 超过 400 行，审查成本高",
                        evidence=f"+{change.added_lines}/-{change.removed_lines}",
                        suggestion="拆分修改或说明为什么必须一次完成",
                        blocking=False,
                    )
                )
            for line_number, text in _added_lines(change):
                if _SECRET_RE.search(text):
                    findings.append(
                        ReviewFinding(
                            severity=ReviewSeverity.CRITICAL,
                            rule="possible_secret",
                            path=change.path,
                            line=line_number,
                            message="新增内容疑似包含密钥/凭据",
                            evidence=text[:240],
                            suggestion="移除秘密并使用环境变量/审批通道",
                            blocking=True,
                        )
                    )
                for rule, pattern, severity in _DANGEROUS_ADDITIONS:
                    if pattern.search(text):
                        findings.append(
                            ReviewFinding(
                                severity=severity,
                                rule=rule,
                                path=change.path,
                                line=line_number,
                                message=f"新增内容包含高风险模式: {rule}",
                                evidence=text[:240],
                                suggestion="使用 argv-only/受控 API，或进行人工安全审查",
                                blocking=True,
                            )
                        )
                if _DEBUG_RE.search(text) and (
                    change.path.startswith("src/") or change.path.startswith("src\\")
                ):
                    findings.append(
                        ReviewFinding(
                            severity=ReviewSeverity.LOW,
                            rule="debug_statement",
                            path=change.path,
                            line=line_number,
                            message="新增内容包含调试输出/断点",
                            evidence=text[:240],
                            suggestion="确认是否应保留；生产代码通常应移除",
                            blocking=False,
                        )
                    )
        if changes.dirty_paths and any(
            change.path in set(changes.dirty_paths) for change in changes.changes
        ):
            findings.append(
                ReviewFinding(
                    severity=ReviewSeverity.HIGH,
                    rule="dirty_target_touched",
                    path=",".join(changes.dirty_paths),
                    line=1,
                    message="修改了已有未提交用户变更的文件",
                    evidence="ChangeSet.dirty_paths",
                    suggestion="不要覆盖用户修改；改为人工合并",
                    blocking=True,
                )
            )
        if not changes.scope_ok and not any(
            finding.rule == "outside_change_scope" for finding in findings
        ):
            findings.append(
                ReviewFinding(
                    severity=ReviewSeverity.HIGH,
                    rule="scope_not_ok",
                    path=".",
                    line=1,
                    message="ChangeSet 报告扫描截断或范围异常",
                    evidence="ChangeSet.scope_ok=false",
                    suggestion="缩小工作区或重新采集基线",
                    blocking=True,
                )
            )
        source_changed = any(
            change.path.startswith(("src/", "src\\")) for change in changes.changes
        )
        test_changed = any(
            change.path.startswith(("tests/", "tests\\")) for change in changes.changes
        )
        if source_changed and not test_changed:
            findings.append(
                ReviewFinding(
                    severity=ReviewSeverity.MEDIUM,
                    rule="test_evidence_missing",
                    path=".",
                    line=1,
                    message="源码有修改但本轮没有测试文件修改；需要确认现有测试覆盖",
                    evidence="ChangeSet paths",
                    suggestion="补充测试，或在报告中明确现有测试为何足够",
                    blocking=False,
                )
            )
        return ReviewResult(
            findings=tuple(findings),
            blocking=any(finding.blocking for finding in findings),
            reviewed_at=utc_now_iso(),
        )


def _added_lines(change: FileChange) -> list[tuple[int, str]]:
    """Return (new-file line, text) for added lines using real hunk headers."""

    result: list[tuple[int, str]] = []
    current_new = 0
    for line in change.diff.splitlines():
        if line.startswith("@@"):
            match = re.search(r"\+(\d+)(?:,\d+)?", line)
            if match:
                current_new = int(match.group(1))
            continue
        if line.startswith(("---", "+++")):
            continue
        if _ADDED_LINE_RE.match(line):
            result.append((current_new, line[1:]))
            current_new += 1
        elif line.startswith("-"):
            continue
        else:
            current_new += 1
    return result
