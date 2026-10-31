# Task 015-C 验收报告 · AgentRegistry + ResourceManager

- 日期：2026-10-31
- 仓库：`E:\deepagents-coding-agent`
- 分支：`main`
- Python 3.12.13
- DeepAgents 0.7.32 / LangGraph 1.2.18 / LangChain 1.4.7 / Textual 8.2.8

## 1. 实际修改文件

新增：

- `src/dca/multiagent/registry.py`
- `src/dca/multiagent/resources.py`
- `tests/unit/test_registry_resources.py`
- `docs/TASK015C_AUDIT.md`
- `docs/TASK015C_ARCHITECTURE.md`
- `ACCEPTANCE_TASK015C.md`

修改：

- `src/dca/multiagent/executor.py`
- `src/dca/multiagent/__init__.py`
- `src/dca/tui/controller.py`

文档同步：

- `README.md`
- `AGENTS.md`
- `ARCHITECTURE.md`
- `TESTING.md`
- `SECURITY.md`

## 2. 新增类和方法

### AgentRegistry

- `AgentProfile`
  - `validate()`
  - `to_dict()`
- `AgentRegistry`
  - `register()`
  - `get()`
  - `for_role()`
  - `available()`
  - `resolve_for_task()`
  - `validate_task()`
  - `as_dict()`
- 异常：
  - `AgentRegistryError`
  - `DuplicateAgent`
  - `AgentNotFound`
  - `AgentDisabled`
  - `AgentCapabilityError`
- `default_profiles()`
- `default_registry()`

### ResourceManager

- `ResourceManager`
  - `acquire()`
  - `snapshot()`
- `ResourceLease`
  - `release()`
  - `released`
  - 上下文管理器
- `ResourceSnapshot`
- 异常：
  - `ResourceError`
  - `ResourceTimeout`
  - `ResourceCancelled`

### Executor 接入

`SessionSubTaskExecutor.__init__` 新增：

- `registry: AgentRegistry | None`
- `resources: ResourceManager | None`

`__call__` 现在：

```text
resolve profile
  -> 失败则 agent_unavailable，不启动 Agent
  -> resources.acquire(...)
       -> 等待超时 resource_timeout
       -> 等待取消 resource_cancelled
  -> _run(profile)
  -> Lease 自动释放
```

使用的仍是：

- `AgentProfile.allowed_tools` → `SessionConfig.allowed_tools` → `ToolContext` → `build_tools`；
- `AgentProfile.read_only` → `SessionConfig.read_only`；
- `ChangeSetManager` 写范围。

## 3. 实际调用链

```text
TuiController.run_team
  -> MultiAgentCoordinator
       -> TaskStore
       -> TaskScheduler
            -> SessionSubTaskExecutor
                 -> AgentRegistry.resolve_for_task
                 -> ResourceManager.acquire
                 -> ChangeSetManager (Coding)
                 -> TaskSessionManager
                 -> AgentAdapter / DeepAgents
                 -> ResourceLease.release
```

## 4. AgentRegistry 实现证据

- 默认四角色来自 `ROLE_TOOLS`，不是另造工具权限；
- `AgentProfile.validate()` 拒绝超出 `ROLE_TOOLS` 的工具；
- Research/Test/Review 必须 read_only，且不能含 `edit_file`；
- Coding 必须可写，但写路径仍由 `ChangeSetManager` 限制；
- 禁用角色抛 `AgentDisabled`；
- capability 不匹配抛 `AgentCapabilityError`；
- Executor 在调用 `TaskSessionManager` 之前完成解析，失败时模型调用次数为 0（测试断言 `ScriptedModel.index == 0`）。

## 5. ResourceManager 实现证据

- `Condition` + 显式计数器，不使用嵌套锁；
- 全局 `max_concurrency`；
- 独立 `max_read_concurrency` / `max_write_concurrency`；
- 每 Agent `max_concurrency`（executor 传入 `profile.max_concurrency`）；
- `workspace_writes: set[str]` 保证同一工作区写互斥；
- 只读任务不获取 workspace 写锁；
- `ResourceLease.release()` 幂等；
- `snapshot()` 提供 running/read/write/waiting/locked_workspaces；
- 等待支持 timeout 和 `CancelToken`。

## 6. 测试结果

### 新增测试

```text
.\.venv\Scripts\python.exe -m pytest tests/unit/test_registry_resources.py -q
13 passed
```

覆盖：

1. 注册/查询/重复注册/不存在；
2. 禁用 Agent；
3. capability 不匹配；
4. 角色工具白名单；
5. Research/Test/Review 只读；
6. Coding 授权工具；
7. 全局并发；
8. 只读并发；
9. 写并发；
10. 同工作区写互斥；
11. 不同工作区写并发；
12. 只读不被 workspace 写锁阻塞；
13. 异常释放；
14. 取消释放；
15. 等待超时；
16. 重复释放；
17. 每 Agent 并发；
18. 12 线程并发压力（峰值 ≤ 2）；
19. Executor + Registry + Resource；
20. Test/Review 无法 `edit_file`；
21. 禁用/资源超时不启动模型；
22. 任务执行超时后资源计数归零。

### 原有回归

```text
.\.venv\Scripts\python.exe -m pytest -q --ignore=tests/unit/test_task_store.py --ignore=tests/unit/test_registry_resources.py
277 passed
exit 0
```

### 全量

```text
.\.venv\Scripts\python.exe -m pytest -q
307 passed, 0 skipped
exit 0
```

### 静态检查

```text
ruff check src tests
All checks passed!  exit 0

mypy src
Success: no issues found in 69 source files
exit 0
```

覆盖率：

```text
coverage total: 85
```

## 7. 并发与异常释放实测

- 12 个线程混合读/写，峰值 `snapshot().running <= 2`；
- 同 workspace 写任务超时等待返回空；
- 异常路径 `with resources.acquire(...): raise` 后 `running == 0`；
- 取消路径 `CancelToken.cancel()` 后等待线程收到 `ResourceCancelled`；
- 同一 Lease 释放两次后计数不为负；
- 资源等待超时返回 `resource_timeout`，Executor 不调用模型；
- 禁用 Agent 返回 `agent_unavailable`，模型调用次数为 0。

## 8. 尚未解决的问题

1. **硬超时线程回收**：底层模型请求可能不响应取消；Lease 只能在线程退出时释放，不强行释放以避免两个写任务同时写。
2. **Scheduler 与 ResourceManager 双层限制**：Scheduler 保留 worker 池和既有 max_concurrency/max_write_concurrency；ResourceManager 负责运行期策略和 workspace 锁。两层默认值一致，但没有合并成一个调度队列。
3. **工作区仍共享**：未实现 Git Worktree，写任务仍串行。
4. **无持久化租约**：进程崩溃后资源计数不进入 TaskStore；恢复只处理任务状态。
5. **无完整 TUI 监控**：`/tasks` 只显示资源快照，没有实时 TaskMonitorScreen。
6. **无真实模型 E2E**：所有测试使用 ScriptedModel/Fake，未验证真实 provider 的并发/取消。

## 9. 与原设计不一致的地方

- 原计划将 ResourceManager 作为唯一并发入口；为不重写 TaskScheduler，实际保留 Scheduler 的 worker/写上限，ResourceManager 在 Executor 层申请策略资源与 workspace 锁。
- 原设计提到“等待资源超时/取消”，已实现；但底层执行线程硬中断仍未实现。
- 原设计允许 AgentProfile `max_concurrency`；已实现每 Agent 计数，但未持久化。

## 10. 下一阶段建议

Task 015-D：

1. TaskMonitorScreen：显示 Registry/Resource 快照与任务依赖；
2. 资源租约诊断事件；
3. 真实 provider usage/预算；
4. 评估把 Scheduler 的写并发收敛到 ResourceManager，消除双层限制；
5. 不在本阶段实现 Git Worktree/ReviewManager。
