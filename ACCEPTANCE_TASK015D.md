# Task 015-D 验收报告 · TaskMonitor 与资源治理可观测性

- 日期：2026-10-31
- 仓库：`E:\deepagents-coding-agent`
- 分支：`main`
- Python 3.12.13
- DeepAgents 0.7.32 / LangGraph 1.2.18 / LangChain 1.4.7 / Textual 8.2.8

## 1. 修改文件

### 新增

- `src/dca/tui/task_monitor.py`
- `tests/unit/test_task_monitor.py`
- `docs/TASK015D_AUDIT.md`
- `docs/TASK015D_ARCHITECTURE.md`
- `adr/003-concurrency-responsibility.md`
- `ACCEPTANCE_TASK015D.md`

### 修改

- `src/dca/multiagent/resources.py`
  - `ResourceEvent`
  - `ResourceLease.task_id/plan_id`
  - `ResourceManager` event callback
  - `resource_waiting` / `resource_acquired` / `resource_released`
- `src/dca/multiagent/store.py`
  - 状态事件类型映射为 `task_ready/task_started/...`
- `src/dca/multiagent/executor.py`
  - 资源申请携带 `task_id/plan_id`
- `src/dca/multiagent/__init__.py`
  - 导出 ResourceEvent
- `src/dca/tui/controller.py`
  - `monitor_plans()`
  - `monitor_data()`
  - 资源事件持久化 callback
- `src/dca/tui/app.py`
  - `/monitor`
  - TaskMonitorScreen CSS
- `tests/unit/test_registry_resources.py`
  - 资源事件测试
  - Scheduler worker 等待资源测试

### 文档

- `README.md`
- `AGENTS.md`
- `ARCHITECTURE.md`
- `SECURITY.md`
- `TESTING.md`
- `docs/MULTI_AGENT.md`

## 2. 新增类和方法

### TaskMonitor

- `TaskMonitorScreen`
  - `compose()`
  - `refresh_data(plan_id)`
  - `action_refresh()`
  - `action_close()`
  - `on_select_changed()`
  - `on_data_table_row_selected()`
- `MonitorSnapshot`

### ResourceEvent / resources

- `ResourceEvent`
- `ResourceManager.set_event_handler()`
- `ResourceManager` 构造参数 `on_event`
- `ResourceLease.task_id`
- `ResourceLease.plan_id`

### Controller

- `TuiController.monitor_plans()`
- `TuiController.monitor_data(plan_id)`
- `TuiController._on_resource_event(event)`

## 3. 实际调用链

```text
TUI /monitor
  -> TaskMonitorScreen
       -> TuiController.monitor_plans()
            -> TaskStore.list_plans()
       -> TuiController.monitor_data(plan_id)
            -> TaskStore.get_plan()
            -> TaskStore.list_tasks()
            -> TaskStore.list_events()
            -> AgentRegistry.available()
            -> ResourceManager.snapshot()
       -> DataTable / Static / RichLog

运行中资源事件：
SessionSubTaskExecutor
  -> ResourceManager.acquire(task_id, plan_id, agent_id, ...)
       -> resource_waiting
       -> resource_acquired
       -> ResourceLease.release()
       -> resource_released
  -> TuiController._on_resource_event
       -> TaskStore.append_event
       -> TaskMonitorScreen 可读取
```

## 4. 监控数据来源

| 显示项 | 来源 | 持久化 |
|---|---|---|
| plan_id/目标/创建时间 | `task_plans` | 是 |
| 总/完成/失败/运行/等待/待复核 | `sub_tasks` 实时统计 | 是 |
| task_id/objective/agent/role/status | `sub_tasks` | 是 |
| dependencies | `sub_tasks.dependencies_json` | 是 |
| started/finished/error | `sub_tasks` | 是 |
| files_changed | `result_json.files_changed` | 是 |
| 状态事件 | `task_events` | 是 |
| Agent 配置 | `AgentRegistry.available()` | 内存配置 |
| Agent 当前任务 | running SubTask 派生 | 派生 |
| 资源当前值 | `ResourceManager.snapshot()` | 瞬时 |
| 资源历史 | `task_events` 中的 resource_* | 是 |
| 线程/模型消息 | 不采集 | 否 |

## 5. 事件持久化

任务状态事件：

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

资源事件：

```text
resource_waiting
resource_acquired
resource_released
```

资源事件包含：

- event_type
- task_id
- plan_id
- agent_id
- workspace_id
- write
- timestamp
- waited_s（acquired）

不保存 API Key、模型消息、完整敏感上下文。

### 瞬时信息

- `ResourceSnapshot` 的当前计数不持久化；
- 线程 ID、模型请求状态不采集；
- Agent 当前执行任务由 running SubTask 派生，不单独持久化。

## 6. 双层并发审计

详见 `adr/003-concurrency-responsibility.md`。

实际结论：

- Scheduler 有 `ThreadPoolExecutor(max_workers=2)` + `max_write_concurrency=1`；
- ResourceManager 有全局 2、读 2、写 1、每 Agent 限制；
- **存在重复限制**；
- 默认配置一致，不会突破；
- 如果 ResourceManager 容量更小，Scheduler worker 会等待资源，占用 worker 但不会死锁；
- 本轮不删除任何一层，保留并增加监控/ADR；
- 新增测试 `test_scheduler_workers_wait_for_resource_without_deadlock`：
  - Scheduler max_concurrency=2；
  - ResourceManager max_concurrency=1；
  - 两个 read task 均完成；
  - 资源峰值 1；
  - 最终 running=0。

## 7. 测试结果

### TaskMonitor 测试

```text
.\.venv\Scripts\python.exe -m pytest tests/unit/test_task_monitor.py -q
4 passed
```

覆盖：

- TaskMonitor 从真实 TaskStore/Registry/ResourceManager 读取；
- 历史计划列表；
- 运行中任务；
- 依赖显示；
- Agent 状态；
- ResourceSnapshot；
- 资源事件；
- 失败/待复核；
- 数据库不可用；
- TUI `/monitor` 打开、刷新、关闭。

### Registry/Resource 测试

```text
.\.venv\Scripts\python.exe -m pytest tests/unit/test_registry_resources.py -q
15 passed
```

包含资源事件和 Scheduler worker 等待资源测试。

### 原 TaskStore 测试

```text
.\.venv\Scripts\python.exe -m pytest tests/unit/test_task_store.py -q
17 passed
```

### 原回归

```text
.\.venv\Scripts\python.exe -m pytest -q --ignore=tests/unit/test_task_store.py --ignore=tests/unit/test_registry_resources.py --ignore=tests/unit/test_task_monitor.py
277 passed
exit 0
```

### 全量

```text
.\.venv\Scripts\python.exe -m pytest -q
313 passed, 0 skipped
exit 0
```

### 静态检查

```text
ruff format --check src tests
110 files already formatted
exit 0

ruff check src tests
All checks passed!
exit 0

mypy src
Success: no issues found in 70 source files
exit 0
```

覆盖率：

```text
TOTAL 85%
multiagent/resources.py 94%
tui/task_monitor.py 92%
multiagent/store.py 91%
```

## 8. 已知限制

- TaskMonitor 是手动/按钮刷新，不是实时推送；
- ResourceSnapshot 不持久化；
- 没有 Agent 任务映射表，当前任务从 running SubTask 派生；
- 没有硬线程终止；
- 双层并发限制仍存在，已记录 ADR，未重写 Scheduler；
- 共享 workspace，无 Git Worktree；
- 没有真实 provider E2E；
- 资源事件持久化依赖 TUI callback；没有独立的后台事件总线。

## 9. 与原设计的差异

- 原设计倾向单一 ResourceManager 准入；实际保留 Scheduler 的 worker/写限制，
  ResourceManager 在 Executor 层管理策略/锁，避免重写 Scheduler 造成回归。
- TaskMonitor 通过手动刷新读取 SQLite + 内存快照，没有引入实时事件总线。
- 资源事件由 ResourceManager callback 写入 TaskStore，不是独立 events 表。

## 10. 下一步建议

Task 015-E 候选：

1. 实时事件推送到 TaskMonitor；
2. 资源租约诊断/超时事件持久化；
3. 用真实数据评估是否收敛双层并发；
4. 后续 Worktree/ReviewManager 不提前实现。
