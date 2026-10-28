"""Project policy file (``.dca/policy.toml``) loading.

Policy is data, not a decision.  Only :class:`PermissionService` turns it into
allow/deny/ask.  A missing file means the built-in strict defaults, never
"allow everything".  A malformed file fails closed.
"""

from __future__ import annotations

import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dca.errors import DcaError


class PolicyError(DcaError):
    error_type = "policy_error"


@dataclass(frozen=True)
class TestCommand:
    command_id: str
    argv: tuple[str, ...]
    timeout_s: float = 0.0


@dataclass(frozen=True)
class Policy:
    allow_commands: tuple[tuple[str, ...], ...] = ()
    test_commands: dict[str, TestCommand] = field(default_factory=dict)
    allow_shell: bool = False
    allow_network: bool = False
    source: Path | None = None

    @classmethod
    def load(cls, workspace_root: Path) -> Policy:
        path = workspace_root / ".dca" / "policy.toml"
        if not path.exists():
            return cls()
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise PolicyError(f"无法解析策略文件 {path}: {exc}") from exc
        return cls.from_mapping(data, source=path)

    @classmethod
    def from_mapping(cls, data: dict[str, Any], *, source: Path | None = None) -> Policy:
        exec_section = data.get("exec", {})
        if not isinstance(exec_section, dict):
            raise PolicyError("[exec] 必须是表")
        allow = _parse_allow_commands(exec_section.get("allow_commands", []))
        allow_shell = _parse_bool(exec_section.get("allow_shell", False), "exec.allow_shell")
        allow_network = _parse_bool(exec_section.get("allow_network", False), "exec.allow_network")
        tests: dict[str, TestCommand] = {}
        commands = data.get("test", {}).get("commands", {})
        if not isinstance(commands, dict):
            raise PolicyError("[test.commands] 必须是表")
        for command_id, raw in commands.items():
            if not isinstance(raw, dict):
                raise PolicyError(f"test.commands.{command_id} 必须是表")
            argv_raw = raw.get("argv")
            if argv_raw is None and isinstance(raw.get("command"), str):
                argv_raw = _split_command(raw["command"])
            if not isinstance(argv_raw, list) or not argv_raw:
                raise PolicyError(f"test.commands.{command_id}.argv 必须是非空字符串数组")
            argv = _validate_argv(argv_raw, f"test.commands.{command_id}.argv")
            timeout = raw.get("timeout_s", 0.0)
            if not isinstance(timeout, (int, float)) or timeout < 0:
                raise PolicyError(f"test.commands.{command_id}.timeout_s 必须是非负数")
            tests[str(command_id)] = TestCommand(
                command_id=str(command_id), argv=tuple(argv), timeout_s=float(timeout)
            )
        return cls(
            allow_commands=allow,
            test_commands=tests,
            allow_shell=allow_shell,
            allow_network=allow_network,
            source=source,
        )

    def test_command(self, command_id: str) -> TestCommand | None:
        return self.test_commands.get(command_id)

    def allows_argv(self, argv: tuple[str, ...]) -> bool:
        """True only for an explicit allow-list prefix match."""

        if not argv:
            return False
        for prefix in self.allow_commands:
            if len(argv) < len(prefix):
                continue
            if _same_executable(argv[0], prefix[0]) and tuple(argv[1 : len(prefix)]) == prefix[1:]:
                return True
        return False


def _parse_bool(raw: Any, label: str) -> bool:
    if isinstance(raw, bool):
        return raw
    raise PolicyError(f"{label} 必须是布尔值")


def _parse_allow_commands(raw: Any) -> tuple[tuple[str, ...], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise PolicyError("[exec].allow_commands 必须是数组")
    parsed: list[tuple[str, ...]] = []
    for item in raw:
        if isinstance(item, str):
            argv = _split_command(item)
        elif isinstance(item, list):
            argv = _validate_argv(item, "[exec].allow_commands")
        else:
            raise PolicyError("[exec].allow_commands 的每一项必须是字符串或字符串数组")
        if argv:
            parsed.append(tuple(argv))
    return tuple(parsed)


def _split_command(command: str) -> list[str]:
    try:
        return shlex.split(command, posix=True)
    except ValueError as exc:
        raise PolicyError(f"无法解析命令 {command!r}: {exc}") from exc


def _validate_argv(raw: list[Any], label: str) -> list[str]:
    argv: list[str] = []
    for part in raw:
        if not isinstance(part, str) or not part:
            raise PolicyError(f"{label} 的每个参数必须是非空字符串")
        if "\x00" in part:
            raise PolicyError(f"{label} 含 NUL 字节")
        argv.append(part)
    if not argv:
        raise PolicyError(f"{label} 不能为空")
    return argv


def _same_executable(left: str, right: str) -> bool:
    left_path = Path(left)
    right_path = Path(right)
    left_name = left_path.name.casefold()
    right_name = right_path.name.casefold()
    left_stem = left_path.stem.casefold()
    right_stem = right_path.stem.casefold()
    left_full = str(left_path).casefold()
    right_full = str(right_path).casefold()
    return left_name == right_name or left_full == right_full or left_stem == right_stem
