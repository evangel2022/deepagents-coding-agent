"""Terminal approval UI.

This is a human decision channel, not a sandbox.  It prints the complete argv
and paths and returns an allow/deny; the Tool Layer executes only after the
Permission Service records the decision.
"""

from __future__ import annotations

import json
import sys

from dca.services.permission import ApprovalRequest, ApprovalResponse


class ConsoleApprovalHandler:
    def decide(self, request: ApprovalRequest) -> ApprovalResponse:
        print("", file=sys.stderr)
        print("=" * 72, file=sys.stderr)
        print(f"需要审批: {request.tool}  (call {request.tool_call_id})", file=sys.stderr)
        if request.path:
            print(f"  路径: {request.path}", file=sys.stderr)
        if request.argv:
            print(
                f"  命令(argv): {json.dumps(list(request.argv), ensure_ascii=False)}",
                file=sys.stderr,
            )
        if request.cwd:
            print(f"  工作目录: {request.cwd}", file=sys.stderr)
        print(f"  风险: {request.risk}", file=sys.stderr)
        print(f"  详情: {request.details}", file=sys.stderr)
        print(
            "  注意: 审批不是操作系统级沙箱；已批准的子进程仍可访问工作区外资源。", file=sys.stderr
        )
        print("=" * 72, file=sys.stderr)
        for _ in range(3):
            try:
                answer = input("允许? [y]es / [n]o / [a]lways(本会话同参数): ").strip().lower()
            except EOFError:
                print("审批通道已关闭，按拒绝处理。", file=sys.stderr)
                return ApprovalResponse(False, reason="approval_channel_closed")
            if answer in {"y", "yes", "a", "always"}:
                return ApprovalResponse(True, remember=answer in {"a", "always"})
            if answer in {"n", "no", ""}:
                return ApprovalResponse(False, reason="user_denied")
            print("请输入 y、n 或 a。", file=sys.stderr)
        return ApprovalResponse(False, reason="invalid_input")
