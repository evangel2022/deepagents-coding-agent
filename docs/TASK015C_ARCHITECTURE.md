# Task 015-C 架构 · AgentRegistry 与 ResourceManager

## 1. 范围

本阶段新增：

- AgentRegistry：角色、能力、工具白名单、read_only、enabled、timeout 配置；
- ResourceManager：全局/读/写并发、每 Agent 并发、工作区写锁、等待取消/超时、统计；
- SessionSubTaskExecutor 在启动 Agent 前解析 Registry 并申请资源；
- TUI 共享一个 Registry 与 ResourceManager。

不包含：

- DeepAgents 内置 `task` 工具；
- Git Worktree、Diff 合并；
- 完整 TaskMonitorScreen；
- 分布式队列/Redis/消息队列；
- 真实外部模型 E2E。

## 2. 调用链

```text
TuiController.run_team
  -> MultiAgentCoordinator
       -> TaskStore (TaskPlan/SubTask/TaskEvent)
       -> TaskScheduler
            -> SessionSubTaskExecutor
                 -> AgentRegistry.resolve_for_task(role, task_type)
                 -> ResourceManager.acquire(workspace, write, timeout, cancel, agent)
                      -> global/read/write slot
                      -> per-agent slot
                      -> workspace write lock
                 -> ChangeSetManager (Coding)
                 -> TaskSessionManager
                 -> AgentAdapter
                 -> DeepAgents
                 -> ResourceLease.release()  (finally/context manager)
```

## 3. AgentRegistry

```python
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
```

默认 Agent：

| agent_id | role | read_only | 关键限制 |
|---|---|---|---|
| research | research | 是 | 无 `edit_file` |
| coding | coding | 否 | 仍需 `ChangeSetManager` 写范围 |
| test | test | 是 | 只能 `run_tests`，无 `edit_file` |
| review | review | 是 | 无 `edit_file` |

注册表规则：

- `AgentRegistry.register()` 重复 ID 抛 `DuplicateAgent`；
- `get()` 不存在抛 `AgentNotFound`；
- `for_role()` 优先启用 Profile，全部禁用抛 `AgentDisabled`；
- `resolve_for_task()` 检查 capabilities；
- Profile 的 `allowed_tools` 必须是 `ROLE_TOOLS[role]` 子集；
- read_only 角色不能拥有 `edit_file`；
- 不保存 API Key/密码。

执行前的实际权限链：

```text
AgentProfile.allowed_tools
  -> SessionConfig.allowed_tools
  -> ToolContext.allowed_tools
  -> build_tools() 过滤
```

`read_only=True` 继续走现有 `SessionConfig.read_only` / PermissionService，而不是只在 Profile 中声明。

## 4. ResourceManager

```python
with resources.acquire(
    workspace_id,
    write=task.is_write,
    timeout_s=task.timeout_s,
    cancel_token=token,
    agent_id=profile.agent_id,
    max_agent_concurrency=profile.max_concurrency,
) as lease:
    run_agent()
```

生命周期：

```text
检查取消
  -> 检查全局/read/write/agent/workspace 额度
  -> 获取租约
  -> 执行
  -> finally/context manager 释放
```

保证：

- 写任务同一 workspace 互斥；
- 只读任务不获取 workspace 写锁；
- 不同 workspace 写任务受全局/写上限控制，可并发；
- 锁和计数在正常返回、异常、取消、等待超时路径释放；
- Lease.release() 幂等；
- 等待支持 `CancelToken` 和 timeout；
- `snapshot()` 返回 running/read/write/waiting/locked_workspaces。

并发分层：

- `TaskScheduler` 负责依赖调度、worker 池、既有 `max_concurrency`/`max_write_concurrency` 配置；
- `ResourceManager` 负责运行期资源策略、工作区锁和每 Agent 限制；
- 两者使用相同默认容量（2/1），Executor 在 worker 内申请资源，不创建独立调度队列，不引入第二套依赖调度；
- 不嵌套阻塞等待，避免锁顺序反转。

## 5. 异常、取消、超时

- Agent 不存在/禁用/能力不匹配：Executor 直接返回 `agent_unavailable`，不启动模型；
- 资源等待超时：返回 `resource_timeout`，不启动模型；
- 资源等待取消：返回 `resource_cancelled`，不启动模型；
- 执行中异常：`with` 释放 Lease；
- 持久化失败：Scheduler 不发布 succeeded；资源已由 Executor 释放；
- 底层模型请求取消是 best-effort；如果线程不返回，Lease 仍被该线程持有，不做“强制回收”以免两个写任务并写。

## 6. 当前限制

- 资源回收依赖 Executor 的线程返回；没有强制杀死 Python 线程；
- 没有独立工作区/Git Worktree，写任务仍共享 workspace；
- 没有持久化资源租约，进程崩溃后由 TaskStore 恢复为 interrupted/needs_review；
- 没有 TaskMonitorScreen；仅 `/tasks` 显示资源快照；
- `AgentProfile.max_concurrency` 已在 ResourceManager 中作为每 Agent 限制实现；
- 没有真实外部模型资源 E2E。

## 7. 后续扩展

- Task 015-D：TaskMonitorScreen 展示 Registry/Resource 快照；
- 后续：Git Worktree、ReviewManager、真实 provider usage/预算；
- 资源租约可增加 PID/线程标识和诊断事件。
