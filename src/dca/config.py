"""Process-wide configuration constants and the honest security banner."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class SecurityLevel(StrEnum):
    L1 = "L1"


@dataclass(frozen=True)
class SecurityInfo:
    level: str
    name: str
    enabled: tuple[str, ...]
    disabled: tuple[str, ...]


SECURITY = SecurityInfo(
    level="L1",
    name="strict-approval",
    enabled=(
        "工作区路径策略（文件工具）",
        "命令审批 / 命令白名单",
        "JSONL 审计事件",
        "环境变量白名单",
        "命令超时与进程树终止（尽力而为）",
    ),
    disabled=(
        "操作系统级文件隔离",
        "操作系统级网络隔离",
        "对已批准命令的沙箱约束",
    ),
)

SECURITY_BANNER = (
    f"安全等级: {SECURITY.level} {SECURITY.name}\n"
    f"  已启用: {' / '.join(SECURITY.enabled)}\n"
    f"  未启用: {' / '.join(SECURITY.disabled)}\n"
    "  说明: 审批不是操作系统级沙箱；已批准的子进程仍可访问工作区外资源。"
)

DEFAULT_MAX_STEPS = 20
DEFAULT_COMMAND_TIMEOUT_S = 120.0
DEFAULT_TEST_TIMEOUT_S = 600.0
DEFAULT_APPROVAL_TIMEOUT_S = 600.0
DEFAULT_SESSION_TIMEOUT_S = 1800.0
MAX_COMMAND_TIMEOUT_S = 1800.0
OUTPUT_LIMIT_BYTES = 256 * 1024
