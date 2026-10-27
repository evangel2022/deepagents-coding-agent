"""Environment self-check used by ``dca doctor``.

Diagnostics is a service, so the CLI does not need to touch Workspace/Execution
directly (ARCHITECTURE.md R6).
"""

from __future__ import annotations

import importlib.metadata
import os
import platform
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from dca.config import SECURITY_BANNER
from dca.errors import DcaError
from dca.services.execution import _WindowsJob
from dca.services.workspace import WorkspaceService


@dataclass
class DoctorReport:
    lines: list[str] = field(default_factory=list)
    ok: bool = True

    def add(self, label: str, ok: bool, detail: str, *, required: bool = True) -> None:
        tag = "ok" if ok else ("FAIL" if required else "warn")
        self.lines.append(f"[{tag}] {label}: {detail}")
        if not ok and required:
            self.ok = False


def run_doctor(workspace_root: Path, *, model_configured: bool) -> DoctorReport:
    report = DoctorReport()
    report.add("Python", sys.version_info >= (3, 11), platform.python_version())
    for package in ("deepagents", "langchain", "langgraph"):
        try:
            version = importlib.metadata.version(package)
            report.add(package, True, version)
        except importlib.metadata.PackageNotFoundError:
            report.add(package, False, "未安装")

    try:
        workspace = WorkspaceService(workspace_root)
        report.add("工作区", True, str(workspace.root))
    except DcaError as exc:
        report.add("工作区", False, exc.message)
        workspace = None

    if workspace is not None:
        probe = workspace.root / ".dca" / f".doctor-{uuid.uuid4().hex}"
        try:
            probe.parent.mkdir(parents=True, exist_ok=True)
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            report.add(".dca 可写", True, str(probe.parent))
        except OSError as exc:
            report.add(".dca 可写", False, str(exc))

    if sys.platform == "win32":
        job = _WindowsJob.try_create() if _WindowsJob is not None else None
        if job is not None:
            job.close()
            report.add("Windows Job Object", True, "可用（杀树仍为 best-effort）")
        else:
            report.add(
                "Windows Job Object",
                False,
                "不可用；将降级为 taskkill/单进程终止",
                required=False,
            )
    else:
        report.add(
            "Windows Job Object", False, "非 Windows 环境；产品目标为 Windows", required=False
        )

    report.add(
        "模型配置",
        model_configured,
        "已通过 --model/DCA_MODEL 指定" if model_configured else "未指定；dca run 会要求它",
        required=False,
    )
    report.add(
        "操作系统隔离",
        False,
        "未启用（v1 只有审批 + 路径策略 + 审计）",
        required=False,
    )
    report.add("网络隔离", False, "未启用", required=False)
    report.lines.append(SECURITY_BANNER)
    return report


def default_workspace() -> Path:
    return Path(os.getcwd())
