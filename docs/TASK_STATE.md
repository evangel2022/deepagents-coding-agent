# 多 Agent 任务状态机与持久化（Phase A）

## 范围

本阶段只实现：

- TaskStateMachine；
- SQLite TaskStore；
- TaskPlan/SubTask/TaskEvent 持久化；
- 重启恢复；
- 最小 TUI 接入（`/team` 创建计划、`/tasks` 读取历史、启动恢复摘要）。

未实现：AgentRegistry、ResourceManager、TaskMonitorScreen、Git Worktree、
ReviewManager。它们属于后续阶段。

## 数据库位置

```text
<workspace>\.dca\multiagent.db
```

与现有 `<workspace>\.dca\state.db` 分开：

- `state.db` 保持 Session/Turn/Approval 生命周期；
- `multiagent.db` 保存 TaskPlan/SubTask/TaskEvent；
- 不修改现有 Session schema，也不建立第二套 Session 表。

SQLite 设置：

- `PRAGMA journal_mode=WAL`
- `PRAGMA busy_timeout=5000`
- `BEGIN IMMEDIATE` 写入事务
- `PRAGMA user_version` schema version（当前 2）
- 所有 SQL 参数化
- JSON 字段不 pickle 任意对象
- Task/Plan 自由文本经过 `redact_text`；事件 payload 经过 `redact`

## Schema

```text
task_plans
  plan_id PK, user_request, workspace, created_at, updated_at,
  status, metadata_json

sub_tasks
  (plan_id, task_id) PK, parent_task_id, title, objective, task_type, role,
  input_context, workspace_id, timeout_s, estimated_budget,
  dependencies_json, read_paths_json, write_paths_json, allowed_tools_json,
  status, attempt_count, created_at, started_at, finished_at, updated_at,
  error, error_type, result_json, actual_usage_json,
  verification_evidence_json

task_events
  event_id PK, plan_id, task_id, event_type, old_status, new_status,
  timestamp, payload_json
```

索引：

- `task_events(plan_id, timestamp)`
- `task_events(task_id, timestamp)`
- `sub_tasks(plan_id, status)`

## 状态转换

```text
pending   -> ready, blocked, cancelled
ready     -> running, blocked, cancelled
running   -> succeeded, failed, cancelled, interrupted, needs_review, pending(retry)
blocked   -> ready(retry), cancelled
interrupted -> needs_review, ready(safe_recovery), cancelled
needs_review -> ready(safe_recovery), succeeded(safe_recovery), failed
failed    -> ready(retry)
succeeded -> (none)
cancelled -> (none)
```

规则：

- 所有变更由 `TaskStateMachine.transition()` 校验；
- `TaskStore.update_task_status()` 在同一事务内更新 `sub_tasks` 和插入 `task_events`；
- `TaskScheduler._set_status()` 调用 `TaskStateMachine`，并在发布成功前调用持久化 callback；
- 状态时间戳：`updated_at`，首次 running 记录 `started_at`，终态记录 `finished_at`；
- 并发更新由 SQLite `BEGIN IMMEDIATE` 串行化；旧状态不匹配时转换被拒绝；
- 非法转换不会写入事件。

## 调用链

```text
TUI /team
  -> TuiController.run_team
  -> TaskStore.create_plan
  -> decompose_minimal -> SubTask(plan_id)
  -> MultiAgentCoordinator(store=..., plan_id=...)
  -> TaskStore.save_tasks
  -> TaskScheduler
       -> on_transition -> TaskStore.update_task_status
       -> SubTaskEvent -> TUI /tasks
  -> coordinator 验收
  -> TaskStore.update_plan_status
```

`TaskStore` API：

- `create_plan`
- `get_plan`
- `list_plans`
- `save_task` / `save_tasks`
- `get_task`
- `list_tasks`
- `update_task_status`
- `append_event`
- `list_events`
- `recover_incomplete_tasks`

## 恢复

`TaskStore.recover_incomplete_tasks()`：

- `running` 只读任务 → `interrupted`；
- `running` 写任务 → `needs_review`；
- `pending`/`ready` 保留；
- `succeeded`/`failed`/`cancelled` 不变；
- `blocked` 保留；
- 工作区不存在 → 记录 `workspace_missing` 错误，不切换目录；
- 不自动重新执行写任务；
- 不自动把 interrupted 改 ready；安全恢复需要显式策略。

TUI 启动时显示恢复摘要；`/tasks` 从 SQLite 读取最近计划。

## 已知限制

- running 写任务只标记 needs_review，不自动比对基线 Diff；
- 没有恢复外部 Runner 进程 PID 的自动清理；
- 没有 TaskMonitorScreen；
- 没有 token/费用预算；
- 没有独立工作区；
- 失败/取消状态不会被转换成 succeeded。
