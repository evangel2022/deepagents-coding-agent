# Task 015-D 架构 · TaskMonitor 与资源治理可观测性

## 1. 数据来源

| 监控项 | 来源 | 持久化 |
|---|---|---|
| TaskPlan | `TaskStore.list_plans/get_plan` | 是 |
| SubTask | `TaskStore.list_tasks` | 是 |
| 状态/失败/时间 | `sub_tasks` | 是 |
| 任务事件 | `task_events` | 是 |
| Resource 当前快照 | `ResourceManager.snapshot()` | 否，瞬时 |
| Resource 历史事件 | `task_events`，由 ResourceManager callback 写入 | 是 |
| Agent Profile | `AgentRegistry.available()` | 配置在内存，默认 Profile |
| Agent 当前任务 | 由 SubTask `running` 状态派生 | 派生 |
| 模型消息/线程 ID | 不采集 | 否 |

## 2. MonitorScreen

`src/dca/tui/task_monitor.py`：

```text
TaskMonitorScreen(ModalScreen[None])
  - plan Select
  - DataTable: task/role/status/deps/agent/error
  - detail Static: objective/timestamps/files/error
  - agents Static
  - resources Static
  - events RichLog
  - Refresh/Close Buttons
  - BINDINGS: escape, r
```

打开方式：

```text
/monitor
```

数据读取链：

```text
TaskMonitorScreen
  -> TuiController.monitor_plans()
  -> TuiController.monitor_data(plan_id)
       -> TaskStore.get_plan/list_tasks/list_events
       -> AgentRegistry.available()
       -> ResourceManager.snapshot()
```

没有假数据；数据库不可用时显示 `RuntimeError`/`TaskStoreError` 文本。

## 3. 事件模型

### 任务事件

`TaskStore.update_task_status()` 继续在状态事务内写事件，事件类型：

```text
task_created
task_ready
task_started
task_blocked
task_succeeded
task_failed
task_cancelled
task_interrupted
task_needs_review
task_retry
```

### 资源事件

`ResourceManager` 提供：

```python
ResourceEvent(
    event_type, task_id, plan_id, agent_id, workspace_id,
    write, timestamp, payload
)
```

实际事件：

```text
resource_waiting
resource_acquired
resource_released
```

`TuiController` 把 ResourceEvent 写入 `TaskStore.task_events`（payload 仅含
agent/workspace/write/timestamp/等待时长；不含模型消息或凭据）。

## 4. 持久化 vs 瞬时

| 信息 | 类别 | 恢复 |
|---|---|---|
| TaskPlan/SubTask/状态/错误 | 持久化 | 重启可读 |
| 任务状态事件 | 持久化 | 可重放 |
| 资源事件 | 持久化（TUI 接入时） | 可查询历史 |
| `ResourceSnapshot` | 瞬时 | 重启归零 |
| 当前 Agent 任务 | 派生 | 从 running SubTask 重建 |
| 线程/模型消息 | 瞬时/不采集 | 不可恢复 |

## 5. 并发职责

详见 [ADR 003](../adr/003-concurrency-responsibility.md)。

```text
Scheduler:
  依赖、worker 池、既有 max_concurrency/max_write_concurrency

ResourceManager:
  全局/读/写、每 Agent、workspace 写锁、等待超时/取消

Executor:
  先 Registry，再 ResourceManager，再 Session/Agent
```

当前保留双层限制；Monitor 显示 waiting，便于判断 worker 是否被资源等待占用。

## 6. 限制

- 无实时事件推送；通过刷新/重新打开 Monitor 读取；
- ResourceSnapshot 不持久化；
- 没有完整 Agent 任务映射表；从 running SubTask 派生；
- 没有硬线程终止；
- 共享 workspace，无 Git Worktree；
- 无 token/费用数据。
