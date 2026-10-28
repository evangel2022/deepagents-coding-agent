# SPEC · 恢复与取消

- 状态：**已实现 v0.1**
- 版本：1.0
- 关联：`adr/002-session-persistence.md`、`specs/session-turn-lifecycle.md`、
  `ARCHITECTURE.md`、`SECURITY.md`

---

## 1. 三种“恢复”必须分开

| 类型 | 对象 | 本实现 |
|---|---|---|
| Agent 状态恢复 | LangGraph 图状态 | `SqliteSaver` checkpoint + `invoke(None, config)` |
| 应用任务恢复 | Session/Turn/Approval | SQLite `state.db` + 显式 `recover/resume` |
| OS 子进程恢复 | 已启动的命令进程 | **不恢复**；只尝试终止并记录结果 |

**不声明**：exactly-once、自动重放、进程仍然存活检测、跨机器恢复。

## 2. Checkpoint 接口核实（本地实测）

依赖：

```text
deepagents 0.7.32
langgraph 1.2.18
langgraph-checkpoint 4.3.1
langgraph-checkpoint-sqlite 3.1.2
```

〔证据·本地实测〕

- `SqliteSaver.from_conn_string(path)` 创建同步 SQLite checkpointer；
- `create_deep_agent(..., checkpointer=saver)` 可用；
- `graph.invoke(input, {"configurable": {"thread_id": ...}})` 写 checkpoint；
- `graph.get_state(config).next` 给出待执行节点；
- 在节点 `b` 抛异常后，`invoke(None, config)` 从 `b` 继续，节点 `a` 不重跑；
- `graph.get_state(config).config.configurable.checkpoint_id` 可记录引用。

本实现不调用 `interrupt()`，也不使用 `Command(resume=...)`。审批是 Tool Layer 内的同步
ApprovalService；因此恢复时不会用 checkpoint 里的历史 approval 自动批准。

## 3. 恢复流程

### 3.1 应用重启后

```text
dca session recover <session_id>
  -> 读取并验证 Session（工作区、policy hash）
  -> 把所有 queued/running/waiting_approval 标为 interrupted
  -> 把所有 pending approval 标为 expired
  -> 不自动运行 Agent
```

### 3.2 显式恢复 Turn

```text
dca resume <turn_id>
  1. 找到 Session/Turn
  2. 校验 Turn == interrupted
  3. 获取 turn_locks 租约（同一 Turn 只允许一个恢复者）
  4. 校验 Session 工作区/策略（不静默放宽）
  5. 打开 checkpoint，检查存在性/损坏/版本
  6. 检查图状态：
       next 为空          -> 用 checkpoint 恢复应用记录，不重跑模型
       next 含 "tools"    -> 读取 pending tool calls：
                             read_file/search 可安全重放；
                             有副作用工具必须有 pending/recovery-expired 审批，
                             否则 UnsafeResumeError；满足时允许重入，随后重新审批
       其他 next          -> invoke(None, config) 继续
  7. 新的工具调用重新走 Tool Layer / Permission / Approval
  8. 记录新 checkpoint 引用和 Turn 终态
```

### 3.3 错误

| 情形 | 错误 |
|---|---|
| Session/Turn 不存在 | `SessionNotFound` / `TurnNotFound` |
| 工作区真实路径不一致 | `WorkspaceMismatch` |
| policy 文件变化 | `PolicyChangedError` |
| checkpoint 文件/thread 不存在 | `CheckpointMissingError` |
| SQLite/反序列化损坏 | `CheckpointCorruptError` |
| checkpoint 包版本不一致 | `CheckpointIncompatibleError` |
| 图停在 tools 节点且无 pending/recovery-expired 审批证据 | `UnsafeResumeError` |
| 两个恢复者竞争 | `RecoveryConflict` |
| Turn 终态再次运行 | `IllegalTransition` |

## 4. 外部副作用安全

- 已完成并写入 checkpoint 的工具不会因 `invoke(None)` 重跑（测试 `test_agent_resume_does_not_repeat_completed_tool`）。
- 图停在 `tools` 时，只有 pending/recovery-expired 审批能证明副作用尚未开始，才允许重入；
  重入后仍重新审批。已 allowed 或没有审批证据时拒绝，不猜测工具是否完成。
- 审批等待中进程被杀 → 恢复 → 重新审批 → 执行，见
  `test_process_killed_during_approval_resumes_and_asks_again`。
- 若进程在外部命令完成后、应用写 `tool.completed` 前被杀：
  - Turn 仍可能是 `running`；
  - `recover` 标 `interrupted`；
  - `resume` 检查 checkpoint/next，不声称命令未执行；
  - 不自动重放未知完成的命令。
- 取消不撤销已完成的文件写入或子进程副作用。

## 5. 取消

### 5.1 路径

| 路径 | 实现 |
|---|---|
| CLI Ctrl-C | Session 捕获 KeyboardInterrupt → `CancelledError`/`cancelled` → Turn cancelled |
| CLI `dca cancel TURN_ID` | 写 `cancel_requested/reason` 到 SQLite |
| 运行中进程 | `dca-cancel-watcher` 线程每 0.25s 查询标记 → `CancelToken.cancel(reason)` |
| 审批等待 | Permission 轮询 cancel token → 拒绝，不执行工具 |
| 命令执行 | ExecutionService 轮询 token → Job Object/taskkill |
| 排队/中断 Turn | CLI cancel 可直接转 cancelled；无副作用 |

### 5.2 如实记录

- 记录 `cancel_requested`、`cancel_reason`、`cancel_requested_at`；
- 记录 `tool.exec.cancelled` 与 `turn.cancelled`；
- `ExecutionService` 结果包含 `cancelled`、`timed_out`、`tree_kill_degraded`；
- watcher 是轮询，不是中断模型 HTTP 请求；模型调用返回后才最终判定；
- 进程树终止仍是 best-effort；不声称“取消一定没有残留”。

## 6. 审批与恢复

- `approval_id` 持久化；
- 审批记录包含 tool_call_id、args_hash、脱敏参数摘要、risk、status、source、reason；
- `approval.requested` → Turn `waiting_approval`；
- `approval.resolved` → Turn 回到 running；
- 崩溃时 pending 审批由 recovery 标 `expired`；
- 恢复时新的工具调用重新检查当前 policy/权限并重新请求审批；
- **不**从 checkpoint/旧 approval 自动批准。

## 7. 测试矩阵（实际）

| 场景 | 测试 |
|---|---|
| Session 创建/加载/列表 | `test_persistence.py` |
| 合法/非法转换、终态不可逆 | `test_persistence.py` |
| 事件 ID/turn_id/seq | `test_lifecycle.py` |
| checkpoint 保存/恢复/版本 | `test_persistence.py`、`test_lifecycle.py` |
| checkpoint 缺失/损坏/不兼容 | `test_persistence.py` |
| Turn 取消/失败 | `test_lifecycle.py` |
| 审批持久化/拒绝 | `test_lifecycle.py` |
| 审批等待中进程被杀 → 恢复 → 重新审批 | `test_process_killed_during_approval_resumes_and_asks_again` |
| 重复请求/并发恢复 | `test_persistence.py` |
| 应用重启一致性 | `test_persistence.py` |
| 外部副作用不重复 | `test_lifecycle.py::test_agent_resume_does_not_repeat_completed_tool`、`test_manager_resumes_interrupted_turn_from_checkpoint` |

## 8. 已知竞态与限制

1. 没有跨进程 OS 进程存活探测；`runner_pid` 不是安全证明。
2. 取消 watcher 每 0.25s 轮询，存在短暂竞态；模型请求不可中断。
3. 进程在外部命令完成后、事件落盘前被杀，状态只能诊断，不能证明副作用次数。
4. checkpoint 版本严格比较；升级后旧 checkpoint 需迁移或新建 Session。
5. checkpoint 使用 LangGraph 默认 serde；本地 DB 被篡改可能触发反序列化风险，
   应保护 `.dca` 权限。
6. SQLite 事务/租约防重复恢复，但不提供分布式 exactly-once。
7. 策略变化默认拒绝恢复，当前 CLI 未提供 `--accept-policy-change`。
