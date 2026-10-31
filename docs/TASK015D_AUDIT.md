# Task 015-D 只读审计

- 日期：2026-10-31
- 仓库：`E:\deepagents-coding-agent`
- 当前分支：`main`
- 审计范围：TaskStore、TaskStateMachine、TaskScheduler、AgentRegistry、
  ResourceManager、ResourceLease、SubTaskEvent、TuiController、现有 Screen/Command/测试。

## 已持久化

| 数据 | 位置 |
|---|---|
| TaskPlan | `task_plans` |
| SubTask 全部核心字段 | `sub_tasks` |
| 状态/事件 | `task_events`，状态更新与事件同事务 |
| 任务时间戳 | `created_at/started_at/finished_at/updated_at` |
| 失败/错误 | `error/error_type` |
| result / evidence | `result_json/verification_evidence_json` |
| 计划状态 | `task_plans.status` |

事件类型目前：

- `task.created`
- 状态名（`ready`、`running`、`succeeded`、`failed`、`cancelled`、
  `interrupted`、`needs_review`、`pending`）

## 只存在内存

- `ResourceManager` 当前 running/read/write/waiting/workspace locks；
- `ResourceLease` 生命周期；
- `TaskScheduler` 当前 futures / active_writes；
- TUI `last_team` / `_team_coordinator`；
- 子 Agent 当前线程 ID、HTTP 请求状态、真实模型消息；
- `SubTaskEvent` 的 TUI 瞬时分发。

## 可直接复用的事件

- `TaskEventRecord`/`TaskStore.list_events()` 可直接读历史状态；
- `SubTaskEvent` 可用于运行中 TUI 状态文本；
- `ResourceSnapshot` 可直接展示当前资源状态；
- `AgentRegistry.available()` 可展示 Agent Profile；
- `TaskStore.list_plans()`/`list_tasks()` 可用于历史任务。

## 尚无数据来源

- `resource_waiting` / `resource_acquired` / `resource_released` 没有结构化事件；
- 每个 Agent 当前执行任务没有运行时映射；
- 资源等待队列的具体任务 ID 没有暴露；
- TUI 没有 TaskMonitorScreen；
- 没有监控刷新命令；
- 没有资源事件持久化。

## 调度器/资源管理器双层并发

当前真实实现：

```text
TaskScheduler
  - ThreadPoolExecutor(max_workers=max_concurrency=2)
  - max_write_concurrency=1
  - 自己维护 active_writes
Executor
  - AgentRegistry
  - ResourceManager(max_concurrency=2, max_read=2, max_write=1)
  - 每个 Executor 默认创建 ResourceManager
```

结论：

- **存在重复限制**：Scheduler 和 ResourceManager 都限制全局/写并发；
- 默认值一致，不会产生突破，但层数不清晰；
- 若 Scheduler 允许 2 个 worker 而 ResourceManager 只允许 1 个，另一个 worker
  会在 `acquire()` 中等待，造成 worker 占用但不执行；
- `AgentProfile.max_concurrency` 已在 ResourceManager 中作为 per-agent 限制；
- Scheduler 的写 `active_writes` 与 ResourceManager workspace 写锁重复，但当前
  workspace 只有一个，行为一致；
- 直接删除 Scheduler 限制风险较高，本轮不删除，先记录职责和监控。

## Worker 等待资源风险

有。场景：

```text
scheduler max_workers=2
resource max_concurrency=1
task A 持有资源
task B 在 worker 中等待资源
```

B 占用 worker，但 A 完成后 B 才能继续；不会死锁，但降低了 worker 利用率。
本轮通过监控展示 `waiting`，并记录 ADR，暂不重写 Scheduler。

## 本轮新增

- `TaskMonitorScreen`
- `/monitor` 命令
- 资源结构化事件：`resource_waiting`/`resource_acquired`/`resource_released`
- 监控数据快照与测试
- 并发职责 ADR（保留现有双层限制）

## 不重复实现

- 不重写 TaskScheduler；
- 不重写 TaskStore/StateMachine；
- 不实现 Git Worktree/ReviewManager；
- 不引入外部监控依赖；
- 不伪造 token/cost。
