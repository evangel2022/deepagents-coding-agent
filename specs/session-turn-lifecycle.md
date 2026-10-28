# SPEC · Session / Turn 生命周期

- 状态：**已实现 v0.1**
- 版本：1.0
- 适用：Session Service、CLI、Event System、测试
- 关联：`adr/002-session-persistence.md`、`specs/recovery-and-cancellation.md`、
  `ARCHITECTURE.md`、`SECURITY.md`

---

## 1. 目的

定义 Session 和 Turn 的持久化模型、合法状态转换、幂等约束与事件契约，使 CLI
在进程重启后只能看到真实发生过的状态，而不会把内存状态或 checkpoint 当成审计。

## 2. Session

### 2.1 API

`SessionService`（`src/dca/session/service.py`）：

```python
create_session(*, model_label, security_level, config_snapshot, request_id=None)
get_session(session_id)
list_sessions(limit=50)
load_session(session_id, *, accept_policy_change=False)
create_turn(session_id, *, task, request_id=None)
get_turn(turn_id)
list_turns(session_id)
get_session_by_turn(turn_id)
recover_session(session_id)
request_cancel(turn_id, reason)
transition(turn_id, target, ...)
set_checkpoint(...)
```

### 2.2 加载不变量

- 工作区必须存在且真实路径与 `real_workspace_root` 一致；
- 当前 policy 必须能解析；
- 当前 `policy_sha256` 必须等于创建时的值，除非调用方显式
  `accept_policy_change=True`；
- 不因恢复而放宽 `security_level`、`read_only`、审批策略；
- 任何不一致 fail closed，返回结构化错误。

### 2.3 配置快照

`config_snapshot` 保存不影响秘密的配置：安全等级、模型标签、max_steps、
read_only、approval_timeout_s。Task 文本保存在 Turn，不写入 Session 配置快照。

## 3. Turn 状态机

### 3.1 状态

| 状态 | 含义 | 可恢复 |
|---|---|---|
| `queued` | 已创建，未开始 | 只能由恢复标记为 interrupted |
| `running` | Agent/工具执行中 | 崩溃后 recovery → interrupted |
| `waiting_approval` | 等待审批，工具尚未执行 | 崩溃后 recovery → interrupted；审批过期 |
| `completed` | 正常完成 | 否 |
| `failed` | 不可恢复失败/预算耗尽 | 否 |
| `interrupted` | 进程退出/崩溃后的显式标记 | **只能通过显式 resume** |
| `cancelled` | 用户/远程取消 | 否 |

### 3.2 合法转换

```text
queued            -> running | failed | cancelled | interrupted
running           -> waiting_approval | completed | failed | cancelled | interrupted
waiting_approval  -> running | failed | cancelled | interrupted
interrupted       -> running(仅 resume) | failed | cancelled
completed/failed/cancelled -> 无
```

- 终态不可再次进入 `running`；
- 新任务必须创建新 Turn，不支持重跑旧终态；
- 状态更新使用 `WHERE status = current`，并发修改报 `RecoveryConflict`。

### 3.3 时间与错误

- 创建即写 `created_at`/`updated_at`；
- 第一次进入 running 写 `started_at`；
- completed/failed/cancelled 写 `finished_at`；
- 失败/取消保存 `error_type`、可诊断 `error_message`、结构化 `error_detail`；
- 用 `interrupted` 区分进程中断，用 `cancelled` 区分用户取消，用 `failed` 区分执行失败。

### 3.4 防重

- Session：`request_id` 唯一；重复创建返回已有 Session；
- Turn：`(session_id, request_id)` 唯一；重复 `run` 命中非 queued Turn 时抛
  `DuplicateRequest`，不会执行第二次；
- Turn 序号 `(session_id, ordinal)` 唯一；
- 恢复：`turn_locks` 租约，两个恢复者只有一个成功。

## 4. 事件契约

事件 envelope（`src/dca/events/types.py`）：

```json
{
  "seq": 1,
  "event_id": "e-...",
  "ts": "2026-10-28T...Z",
  "session_id": "s-...",
  "turn_id": "t-...",
  "type": "tool.completed",
  "payload": {}
}
```

必备事件：

| 事件 | 产生点 |
|---|---|
| `turn.created` | 新 Turn 创建后 |
| `turn.started` | 首次 running |
| `turn.resumed` | 显式恢复开始 |
| `agent.progress` | Agent 开始/结束 |
| `tool.started` | Tool Layer 调 Permission 前 |
| `approval.requested` | Permission 请求审批 |
| `approval.resolved` | 允许/拒绝/超时/取消 |
| `tool.completed` | 工具成功完成 |
| `tool.failed` / `tool.denied` / `tool.cancelled` | 工具失败/拒绝/取消 |
| `turn.completed` | Turn 完成 |
| `turn.failed` | Turn 失败/预算耗尽 |
| `turn.cancelled` | Turn 取消 |
| `session.completed/failed/cancelled/budget_exhausted` | Session 终态 |

安全约束：

- `event_id` 唯一；`session_id` 和 `turn_id` 必填（legacy 无持久化路径的 `turn_id` 可为空）；
- `tool.started` 参数对 `edit_file` 只记字符数；完整文件内容不入事件；
- `workspace.diff` 在 JSONL 审计中只保存 `diff_chars`/`diff_recorded=false`，完整 Diff 只在 CLI/内存；
- 密钥按 `events/redact.py` 打码；这是启发式，不保证覆盖任意秘密格式；
- 事件日志是 append-only 审计，不与 checkpoint 合并。

## 5. 与 checkpoint 的关系

| 问 | 答 |
|---|---|
| 能从事件日志恢复 Agent 吗？ | 不能；事件是审计，不是图状态 |
| 能从 checkpoint 恢复 Session 列表吗？ | 不能；checkpoint 不知道 Session/Turn/审批 |
| checkpoint 存在就代表工具完成了吗？ | 不能；工具可能执行到一半或已完成但未写事件 |
| 恢复时自动批准历史审批吗？ | 不；pending 审批过期，重新走当前 Permission |

## 6. CLI

```text
dca run ... [--request-id ID]        # 持久化 Session/Turn，写 checkpoint
dca session list [--cwd DIR]
dca session show SESSION_ID [--cwd DIR]
dca session recover SESSION_ID [--cwd DIR]   # active -> interrupted
dca resume TURN_ID [--cwd DIR]              # 仅 interrupted + checkpoint
dca cancel TURN_ID [--cwd DIR]              # 记录取消标记
```

`dca run` 默认持久化到 `<cwd>/.dca/state.db`；不再有“只运行、不记录”的默认路径。
`dca resume` 的审批仍走 Console/注入 handler；非 TTY 默认拒绝。

## 7. 测试映射

| 场景 | 测试 |
|---|---|
| Session 创建/加载/列表 | `tests/unit/test_persistence.py` |
| 合法/非法转换、终态不可逆 | 同上 |
| 事件 ID/turn_id/seq | `tests/integration/test_lifecycle.py` |
| 重复请求/并发恢复 | `test_persistence.py` |
| 应用重启 | `test_session_and_turn_survive_service_restart` |
| 工作区/策略变化 | `test_session_workspace_mismatch`、`test_session_policy_change...` |
| CLI 查询/取消/恢复拒绝 | `tests/e2e/test_cli.py` |

## 8. 未实现

- Turn 重新运行/重试（终态不可逆；需新建 Turn）；
- 跨 Session 共享/搜索；
- 多进程调度器；
- checkpoint 迁移工具；
- 自动清理旧 Session/Turn/事件；
- OS 级进程存活探测。
