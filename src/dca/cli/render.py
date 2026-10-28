"""Event rendering for the terminal."""

from __future__ import annotations

import sys

from dca.events import Event


class EventRenderer:
    def __init__(self, *, quiet: bool = False) -> None:
        self.quiet = quiet

    def __call__(self, event: Event) -> None:
        if self.quiet:
            return
        event_type = event.type
        payload = event.payload
        if event_type == "session.started":
            print(
                f"[session] {event.session_id} 工作区={payload.get('workspace_root')} "
                f"模型={payload.get('model')}",
                file=sys.stderr,
            )
        elif event_type == "tool.started":
            print(f"[tool] {payload.get('tool')} 开始", file=sys.stderr)
        elif event_type in {"tool.finished", "tool.completed"}:
            summary = payload.get("summary") or {}
            print(f"[tool] {payload.get('tool')} 完成 {summary}", file=sys.stderr)
        elif event_type == "tool.denied":
            print(f"[denied] {payload.get('tool')}: {payload.get('message')}", file=sys.stderr)
        elif event_type == "tool.failed":
            print(
                f"[failed] {payload.get('tool')}: {payload.get('error_type')} "
                f"{payload.get('message')}",
                file=sys.stderr,
            )
        elif event_type == "approval.requested":
            print(f"[approval] {payload.get('tool')} 等待决定", file=sys.stderr)
        elif event_type == "approval.resolved":
            print(
                f"[approval] {payload.get('decision')} ({payload.get('source')})",
                file=sys.stderr,
            )
        elif event_type == "workspace.diff":
            print(
                f"[diff] {payload.get('path')} +{payload.get('added_lines')} "
                f"-{payload.get('removed_lines')}",
                file=sys.stderr,
            )
        elif event_type == "test.finished":
            summary = payload.get("summary") or {}
            print(
                f"[test] {payload.get('command_id')} exit={payload.get('exit_code')} "
                f"passed={summary.get('passed')} failed={summary.get('failed')} "
                f"parser={payload.get('parser')}",
                file=sys.stderr,
            )
        elif event_type == "proc.tree_kill_degraded":
            print("[warn] 进程树终止降级（Job Object 未生效）", file=sys.stderr)
        elif event_type == "audit.degraded":
            print(f"[warn] 审计降级: {payload.get('reason')}", file=sys.stderr)
        elif event_type == "session.completed":
            print("[session] 已完成", file=sys.stderr)
        elif event_type == "session.cancelled":
            print(f"[session] 已取消 ({payload.get('reason')})", file=sys.stderr)
        elif event_type == "session.failed":
            print(f"[session] 失败: {payload.get('message')}", file=sys.stderr)
        elif event_type == "session.budget_exhausted":
            print("[session] 预算/超时耗尽", file=sys.stderr)
