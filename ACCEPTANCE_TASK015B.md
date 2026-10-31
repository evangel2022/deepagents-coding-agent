# Task 015-B 验收报告 · 任务状态机与持久化

- 日期：2026-10-31
- 仓库：`E:\deepagents-coding-agent`
- Python 3.12.13
- DeepAgents 0.7.32
- LangGraph 1.2.18
- LangChain 1.4.7
- Textual 8.2.8
- 结论：**Phase A 已实现并通过真实 SQLite 测试；未实现后续 AgentRegistry、
  ResourceManager、TaskMonitorScreen、Git Worktree、ReviewManager。**

---

## 1. 实施前检查

`git status` 在本轮开始时干净（`main...origin/main`）。

实际源码确认：

- `src/dca/multiagent/models.py`
  - `SubTaskStatus`
  - `AgentRole`
  - `SubTask`
  - `SubTaskResult`
  - `SubTaskEvent`
  - `MultiAgentConfig`
  - `validate_tasks`
- `src/dca/multiagent/scheduler.py`
  - `TaskScheduler`
  - `run`
  - `cancel_all` / `cancel_task`
  - `_set_status` / `_emit`
- `src/dca/multiagent/coordinator.py`
  - `decompose_minimal`
  - `MultiAgentCoordinator.run`
- `src/dca/tui/controller.py`
  - `run_team`
  - `team_summary`
- `src/dca/tui/app.py`
  - `/team`
  - `/tasks`

---

## 2. 新增/修改

新增：

- `src/dca/multiagent/state.py`
  - `TaskStateMachine`
  - `StatusTransition`
- `src/dca/multiagent/store.py`
  - `TaskStore`
  - `TaskStoreError`
  - `TaskPlanRecord`
  - `TaskEventRecord`
  - `RecoverySummary`
- `tests/unit/test_task_store.py`
- `docs/TASK_STATE.md`
- `ACCEPTANCE_TASK015B.md`

修改：

- `src/dca/multiagent/models.py`
  - `SubTaskStatus.INTERRUPTED`
  - `SubTask.plan_id`
  - `created_at` / `started_at` / `finished_at` / `updated_at`
- `src/dca/multiagent/scheduler.py`
  - 所有 `_set_status` 通过 `TaskStateMachine`
  - `on_transition` 持久化钩子
  - 持久化先于内存状态发布
- `src/dca/multiagent/coordinator.py`
  - `store` / `plan_id`
  - 保存 TaskPlan/SubTask
  - 状态写入 SQLite
  - 计划最终状态
- `src/dca/multiagent/__init__.py`
  - 导出 store/state 类型
- `src/dca/tui/controller.py`
  - `recovery_summary`
  - `/team` 创建 TaskPlan
  - `/tasks` 从 TaskStore 读取
- `src/dca/tui/app.py`
  - 启动恢复摘要

---

## 3. 状态机

合法转换：

```text
pending -> ready, blocked, cancelled
ready -> running, blocked, cancelled
running -> succeeded, failed, cancelled, interrupted, needs_review, pending(retry)
blocked -> ready(retry), cancelled
interrupted -> needs_review, ready(safe_recovery), cancelled
needs_review -> ready(safe_recovery), succeeded(safe_recovery), failed
failed -> ready(retry)
succeeded/cancelled -> terminal
```

需要 `safe_recovery=True`：

- `interrupted -> ready`
- `needs_review -> succeeded`

需要 `retry=True`：

- `running -> pending`
- `failed/blocked -> ready`

禁止：

- `failed -> succeeded`
- `cancelled -> succeeded`
- 任意终态无条件重置

---

## 4. SQLite 与事务

数据库：

```text
<workspace>\.dca\multiagent.db
```

关键实现：

- WAL；
- `busy_timeout=5000`；
- `BEGIN IMMEDIATE` 写事务；
- status + event 同一事务；
- 唯一 `(plan_id, task_id)`；
- `PRAGMA user_version` schema version 2；
- 幂等初始化 `CREATE TABLE IF NOT EXISTS`；
- schema v1 → v2 添加 Phase A 列；
- 无 pickle；
- 参数化 SQL；
- 自由文本 `redact_text`，事件 payload `redact`；
- 损坏数据库直接 `TaskStoreError`，不会删除/清空。

---

## 5. 恢复

实际规则：

| 原状态 | 恢复 |
|---|---|
| running 只读 | interrupted |
| running 写 | needs_review |
| pending/ready | 保留 |
| succeeded/failed/cancelled | 保留 |
| blocked | 保留 |
| workspace 不可访问 | 记录错误，不切换 |

TUI 启动调用 `TuiController.recovery_summary()`，显示：

```text
未完成任务恢复: plans=N interrupted=N needs_review=N blocked=N
```

如果 workspace 缺失，额外提示，不自动切换。

`/tasks` 在没有内存 `last_team` 时从 SQLite 读取最近计划和任务。

---

## 6. 测试

实际命令：

```text
.\.venv\Scripts\python.exe -m pytest -q
294 passed, 0 skipped, exit 0

coverage total: 84
ruff format/check: exit 0
mypy: 0 issues in 67 source files
```

新增测试 `tests/unit/test_task_store.py`（17 个）：

1. SQLite 初始化/版本
2. 重复初始化
3. 创建/读取 TaskPlan
4. 创建/读取 SubTask
5. 状态更新
6. 非法转换拒绝且无事件
7. 状态+事件同事务（通过真实 DB 查询）
8. 并发状态更新单赢家
9. 事件查询/retry 历史
10. 重启读取计划/任务
11. running 只读恢复 interrupted
12. running 写恢复 needs_review
13. succeeded 保留
14. cancelled 保留
15. blocked 保留
16. workspace 缺失不切换
17. 数据库损坏不清空
18. 持久化失败不发布 succeeded
19. pending/ready 计划状态保留
20. 自由文本凭据打码

连同原有 `test_multiagent.py` 和 TUI `/team` 测试，全部通过。

---

## 7. 未完成事项

- 没有 AgentRegistry；
- 没有 ResourceManager / token / cost budget；
- 没有 TaskMonitorScreen；
- 没有单任务 TUI 取消/重试/详情；
- 没有独立 Git worktree；
- 没有 ReviewManager；
- 没有真实外部模型团队 e2e；
- running 写任务恢复只标记 needs_review，未自动对比基线 Diff；
- 恢复不清理残留外部 Runner 进程；
- 没有 TaskPlan 的删除/归档 UI。

---

## 8. 下一步建议

Task 015-C：

1. AgentRegistry：角色→模型/tools 配置；
2. ResourceManager：真实 provider usage、token/cost 预算、超预算暂停；
3. 在 Scheduler 中使用 registry/resource manager；
4. 保持现有 TaskStore 状态机不回归。
