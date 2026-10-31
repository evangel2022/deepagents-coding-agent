# Task 015-C 审计（只读阶段）

- 日期：2026-10-31
- 仓库：`E:\deepagents-coding-agent`
- 分支：`main`，工作树在本次审计开始时干净
- 依赖：DeepAgents 0.7.32、LangGraph 1.2.18、LangChain 1.4.7、Textual 8.2.8

## 已实现

| 能力 | 证据 |
|---|---|
| 角色枚举 | `src/dca/multiagent/models.py:27 AgentRole` |
| 角色工具白名单 | `src/dca/multiagent/models.py:35 ROLE_TOOLS` |
| 工具构建过滤 | `src/dca/tools/registry.py:47 ToolContext`; `:67 build_tools`; `:465` allowed_tools 过滤 |
| 子任务执行 | `src/dca/multiagent/executor.py:25 SessionSubTaskExecutor` |
| 全局/写并发 | `src/dca/multiagent/scheduler.py:38 TaskScheduler`; `MultiAgentConfig.max_concurrency/max_write_concurrency` |
| 依赖调度 | `models.validate_tasks`, `scheduler._promote_ready` / `_block_after_failures` |
| 状态机 | `src/dca/multiagent/state.py TaskStateMachine` |
| SQLite 持久化 | `src/dca/multiagent/store.py TaskStore` |
| 协调器 | `src/dca/multiagent/coordinator.py MultiAgentCoordinator` |
| TUI `/team` `/tasks` | `src/dca/tui/controller.py:373`, `src/dca/tui/app.py:690/697` |
| 测试 | `tests/unit/test_multiagent.py`, `tests/unit/test_task_store.py`, TUI team 测试 |

## 部分实现

- 角色权限：`ROLE_TOOLS` 是硬编码映射，没有 Agent Profile/Registry；`SessionSubTaskExecutor` 直接使用 `ROLE_TOOLS[task.assigned_agent]`。
- 并发：`TaskScheduler` 有全局/写并发，但没有工作区级锁，也没有 read concurrency 配置。
- 能力校验：没有 capability 查询；任务只按 role 执行。
- 资源生命周期：没有独立 ResourceManager；异常释放依赖 Session/线程路径。
- 取消等待：Scheduler 有 CancelToken，但没有等待资源期间的取消/超时抽象。

## 未实现

- AgentRegistry / AgentProfile。
- ResourceManager / workspace lock / resource statistics。
- Agent 级 max_concurrency/timeout 配置。
- Registry 与 Executor 的权限解析集成。
- ResourceManager 与 Scheduler/Executor 的集成。
- 资源等待超时和等待期间取消测试。

## 本次新增

- `src/dca/multiagent/registry.py`
- `src/dca/multiagent/resources.py`
- `tests/unit/test_registry_resources.py`
- `docs/TASK015C_ARCHITECTURE.md`
- `ACCEPTANCE_TASK015C.md`

## 不重复实现

- 不重写 `TaskScheduler` 的依赖/状态调度；
- 不重写 `TaskStateMachine`/`TaskStore`；
- 不启用 DeepAgents 内置 `task` 工具；
- 不建立 Redis/消息队列；
- 不实现 Git Worktree、自动 Diff 合并、完整 TaskMonitorScreen；
- 不绕过 `ToolContext.allowed_tools`、`read_only`、`ChangeSetManager`、PermissionService。

## 当前真实调用链

```text
TuiController.run_team
  -> decompose_minimal
  -> MultiAgentCoordinator
       -> TaskStore.save_tasks / plan status
       -> TaskScheduler
            -> SessionSubTaskExecutor
                 -> ROLE_TOOLS[role]
                 -> ChangeSetManager (Coding)
                 -> TaskSessionManager
                 -> AgentAdapter / create_deep_agent
```

## 改造方案

1. `AgentRegistry` 提供 `AgentProfile` 与默认四角色；Profile 的 `allowed_tools` 必须来自/受限于 `ROLE_TOOLS`。
2. `SessionSubTaskExecutor` 先解析 Registry；禁用/能力不匹配直接失败，不启动 Agent。
3. `ResourceManager` 实现全局/读/写计量 + 工作区写锁；上下文管理器保证异常/取消释放。
4. Executor 在启动 `TaskSessionManager` 前申请资源，在 finally 释放；Scheduler 仍保留既有全局 worker/写上限，不新增第二套阻塞限流，ResourceManager 负责策略与工作区锁。
5. 测试覆盖真实线程竞争、超时/取消、重复释放、Registry 权限、Executor 不启动。
