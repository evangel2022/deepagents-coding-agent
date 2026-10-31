"""Agent identity, capability, and tool allow-list registry."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from dca.multiagent.models import ROLE_TOOLS, AgentRole, SubTask


class AgentRegistryError(Exception):
    pass


class AgentNotFound(AgentRegistryError):
    pass


class AgentDisabled(AgentRegistryError):
    pass


class AgentCapabilityError(AgentRegistryError):
    pass


class DuplicateAgent(AgentRegistryError):
    pass


@dataclass(frozen=True)
class AgentProfile:
    agent_id: str
    role: AgentRole
    description: str
    capabilities: frozenset[str]
    allowed_tools: frozenset[str]
    read_only: bool
    enabled: bool = True
    max_concurrency: int = 1
    timeout_s: float = 120.0

    def validate(self) -> None:
        if not self.agent_id.strip():
            raise AgentRegistryError("agent_id 不能为空")
        if not self.description.strip():
            raise AgentRegistryError(f"{self.agent_id} 缺少 description")
        if self.role not in ROLE_TOOLS:
            raise AgentRegistryError(f"{self.agent_id} 使用未知角色: {self.role}")
        if not self.capabilities:
            raise AgentRegistryError(f"{self.agent_id} 缺少 capabilities")
        if not self.allowed_tools:
            raise AgentRegistryError(f"{self.agent_id} 缺少 allowed_tools")
        allowed = ROLE_TOOLS[self.role]
        if not self.allowed_tools.issubset(allowed):
            extra = self.allowed_tools - allowed
            raise AgentRegistryError(f"{self.agent_id} 工具超出角色权限: {sorted(extra)}")
        if self.read_only and "edit_file" in self.allowed_tools:
            raise AgentRegistryError(f"{self.agent_id} 只读角色不能拥有 edit_file")
        if (
            self.role in {AgentRole.RESEARCH, AgentRole.REVIEW, AgentRole.TEST}
            and not self.read_only
        ):
            raise AgentRegistryError(f"{self.agent_id} 的角色必须 read_only")
        if self.role is AgentRole.CODING and self.read_only:
            raise AgentRegistryError("Coding Agent 不能是 read_only")
        if self.max_concurrency < 1:
            raise AgentRegistryError("max_concurrency 必须 >= 1")
        if self.timeout_s <= 0:
            raise AgentRegistryError("timeout_s 必须 > 0")

    def to_dict(self) -> dict[str, object]:
        return {
            "agent_id": self.agent_id,
            "role": self.role.value,
            "description": self.description,
            "capabilities": sorted(self.capabilities),
            "allowed_tools": sorted(self.allowed_tools),
            "read_only": self.read_only,
            "enabled": self.enabled,
            "max_concurrency": self.max_concurrency,
            "timeout_s": self.timeout_s,
        }


def default_profiles() -> tuple[AgentProfile, ...]:
    return (
        AgentProfile(
            agent_id="research",
            role=AgentRole.RESEARCH,
            description="Read-only code and architecture research.",
            capabilities=frozenset({"research", "read", "analysis"}),
            allowed_tools=ROLE_TOOLS[AgentRole.RESEARCH],
            read_only=True,
            max_concurrency=2,
        ),
        AgentProfile(
            agent_id="coding",
            role=AgentRole.CODING,
            description="Implement changes in an explicit write scope.",
            capabilities=frozenset({"coding", "write"}),
            allowed_tools=ROLE_TOOLS[AgentRole.CODING],
            read_only=False,
            max_concurrency=1,
        ),
        AgentProfile(
            agent_id="test",
            role=AgentRole.TEST,
            description="Execute authorized tests and report real evidence.",
            capabilities=frozenset({"test", "test_execution", "read"}),
            allowed_tools=ROLE_TOOLS[AgentRole.TEST],
            read_only=True,
            max_concurrency=1,
        ),
        AgentProfile(
            agent_id="review",
            role=AgentRole.REVIEW,
            description="Read-only review of changes and evidence.",
            capabilities=frozenset({"review", "read"}),
            allowed_tools=ROLE_TOOLS[AgentRole.REVIEW],
            read_only=True,
            max_concurrency=1,
        ),
    )


class AgentRegistry:
    """Immutable-after-registration role/capability registry.

    Profiles contain no credentials.  Tool enforcement remains in
    ``ToolContext.allowed_tools`` and the existing PermissionService; the
    registry only decides which profile is allowed to start.
    """

    def __init__(self, profiles: Iterable[AgentProfile] | None = None) -> None:
        self._profiles: dict[str, AgentProfile] = {}
        for profile in profiles if profiles is not None else default_profiles():
            self.register(profile)

    def register(self, profile: AgentProfile) -> None:
        profile.validate()
        if profile.agent_id in self._profiles:
            raise DuplicateAgent(f"Agent 已注册: {profile.agent_id}")
        self._profiles[profile.agent_id] = profile

    def get(self, agent_id: str) -> AgentProfile:
        profile = self._profiles.get(agent_id)
        if profile is None:
            raise AgentNotFound(f"Agent 不存在: {agent_id}")
        return profile

    def for_role(self, role: AgentRole) -> AgentProfile:
        matches = [profile for profile in self._profiles.values() if profile.role is role]
        if not matches:
            raise AgentNotFound(f"角色没有注册 Agent: {role.value}")
        enabled = [profile for profile in matches if profile.enabled]
        if not enabled:
            raise AgentDisabled(f"角色 Agent 已禁用: {role.value}")
        return enabled[0]

    def available(self) -> tuple[AgentProfile, ...]:
        return tuple(profile for profile in self._profiles.values() if profile.enabled)

    def resolve_for_task(
        self,
        role: AgentRole,
        *,
        required_capabilities: Iterable[str] = (),
    ) -> AgentProfile:
        profile = self.for_role(role)
        required = frozenset(required_capabilities)
        missing = required - profile.capabilities
        if missing:
            raise AgentCapabilityError(f"{profile.agent_id} 缺少能力: {sorted(missing)}")
        return profile

    def validate_task(self, task: SubTask) -> AgentProfile:
        required = {task.task_type} if task.task_type else set()
        return self.resolve_for_task(task.assigned_agent, required_capabilities=required)

    def as_dict(self) -> dict[str, object]:
        return {key: profile.to_dict() for key, profile in self._profiles.items()}


def default_registry() -> AgentRegistry:
    return AgentRegistry(default_profiles())


__all__ = [
    "AgentCapabilityError",
    "AgentDisabled",
    "AgentNotFound",
    "AgentProfile",
    "AgentRegistry",
    "AgentRegistryError",
    "DuplicateAgent",
    "default_profiles",
    "default_registry",
]
