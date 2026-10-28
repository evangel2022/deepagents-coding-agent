# ADR 002 · Session / Turn 持久化与恢复

- 状态：**已接受（Accepted）并实现 v0.1**
- 日期：2026-10-28
- 关联：`ARCHITECTURE.md`、`SECURITY.md`、`specs/session-turn-lifecycle.md`、
  `specs/recovery-and-cancellation.md`、`TESTING.md`
- 前置：ADR 001（引擎选型）；任务 005 的执行内核

---

## 1. 背景

任务 005 的 `TaskSessionManager` 是**单次运行**模型：

- Session ID 随机生成；
- 事件 JSONL 只是审计；
- 没有 Turn 记录；
- 没有 Agent checkpoint；
- 进程退出后无法区分 `completed`、`cancelled`、崩溃中断；
- 审批等待状态只在内存里。

这不足以支持“任务生命周期管理”：查询、列表、加载、恢复、取消和崩溃诊断都需要
应用层持久化。另一方面，**不能把 LangGraph checkpoint 当成任务数据库**，也不能把
应用层 Turn 记录当成“进程已安全结束”的证明。

## 2. 决策

采用**三层分离**：

| 层 | 存储 | 作用 | 不是什么 |
|---|---|---|---|
| Agent 状态 | `<workspace>/.dca/sessions/<session_id>/checkpoints.sqlite` | LangGraph `SqliteSaver` 图状态/待执行节点 | 不是审计日志，不证明子进程结束 |
| 应用任务 | `<workspace>/.dca/state.db` | Session、Turn、Approval、恢复锁 | 不是 Agent 状态快照 |
| 审计事件 | `<workspace>/.dca/sessions/<session_id>/events.jsonl` | 发生过的输入/决策/结果/错误 | 不是 checkpoint，不能单独恢复图状态 |

〔决策〕三者不互相冒充。恢复 Agent、恢复 Turn 记录、重启/确认 OS 子进程是三个不同动作。

## 3. 数据模型

### 3.1 Session

`SessionRecord` 保存：

- `session_id`（`s-...`）
- `created_at` / `updated_at`（UTC ISO-8601，毫秒）
- `workspace_root` / `real_workspace_root`
- `security_level`
- `model_label`
- `policy_sha256`
- `config_snapshot`（安全等级、max_steps、read_only、approval_timeout_s 等）
- `request_id`（唯一，用于幂等）
- `status`（`active` / `closed`）

加载时：

1. 重新用 `WorkspaceService` 解析工作区；
2. 比较保存的 `real_workspace_root`；
3. 重新解析当前 `.dca/policy.toml`；
4. 比较 `policy_sha256`。

工作区或策略变化 ⇒ 默认 `WorkspaceMismatch` / `PolicyChangedError`，**不静默放宽**。
调用方只有显式 `accept_policy_change=True` 才能绕过策略哈希检查；CLI 不暴露该选项。

### 3.2 Turn

状态：

`queued → running → waiting_approval → running → completed | failed | cancelled`

`interrupted` 是崩溃/退出后的可恢复状态；终态 `completed` / `failed` / `cancelled` 不可再次运行。
合法转换定义在 `src/dca/persistence/models.py::ALLOWED_TRANSITIONS`，写库时用
`UPDATE ... WHERE status = current` 防并发覆盖。

Turn 保存：

- 时间：created/updated/started/finished
- 错误：`error_type` / `error_message` / `error_detail`
- 取消：`cancel_requested` / `cancel_reason` / `cancel_requested_at`
- checkpoint 引用：path、thread_id、checkpoint_id、namespace、版本字典
- `resume_count`、`runner_pid`
- 唯一 `(session_id, request_id)` 和 `(session_id, ordinal)`

### 3.3 Approval

独立表，字段包括：

- `approval_id`（`ap-...`）
- session/turn/tool_call_id
- `args_hash` 与**脱敏后的参数摘要**（文件内容只记字符数）
- risk、status、created/expires/resolved、source、reason

恢复时把所有 `pending` 审批标记为 `expired`，**不会自动批准**；新的工具调用必须重新
经过当前权限判定和审批。

## 4. 并发与幂等

- SQLite：WAL、`busy_timeout=5000`、短 `BEGIN IMMEDIATE` 事务；每次操作独立连接。
- `sessions.request_id` 唯一；重复创建返回原 Session。
- `turns(session_id, request_id)` 唯一；`TaskSessionManager` 发现同 request_id 已存在
  非 `queued` Turn 时抛 `DuplicateRequest`，不重新执行。
- `turn_locks` 表提供恢复租约：两个进程同时恢复同一 Turn，只有一个获得租约；
  另一个得到 `RecoveryConflict`。
- 不承诺 exactly-once：租约过期、进程崩溃窗口、外部命令副作用仍需人工诊断。

## 5. Checkpoint

〔证据·本地实测〕`langgraph-checkpoint-sqlite==3.1.2` + `langgraph 1.2.18`：

- `SqliteSaver.from_conn_string(path)` 提供同步 SQLite saver；
- `SqliteSaver.get_tuple({"configurable": {"thread_id": ...}})` 读取最新 checkpoint；
- 一个在节点 `b` 抛错的图，`get_state(config).next == ("b",)`；
- `graph.invoke(None, config)` 从 `b` 继续，已完成节点 `a` **不会重跑**；
- DeepAgents `create_deep_agent(checkpointer=saver)` 接受该 saver，`invoke` 使用
  `configurable.thread_id`。

`CheckpointStore` 额外保存并比较：

- `dca_checkpoint_format = 1`
- `langgraph-checkpoint` 包版本
- `langgraph-checkpoint-sqlite` 包版本

版本不一致 → `CheckpointIncompatibleError`；文件不存在 → `CheckpointMissingError`；
打开/读取失败 → `CheckpointCorruptError`。

## 6. 恢复安全策略

`TaskSessionManager` 的恢复流程：

1. 显式 `dca session recover <session>`（或应用调用 `SessionService.recover_session`）
   将 `queued/running/waiting_approval` 标记为 `interrupted`，并过期 pending approvals；
2. 显式 `dca resume <turn>`；
3. 加载 Session：验证工作区、policy hash；
4. 打开 checkpoint，验证版本/存在性；
5. 检查图状态：
   - `next` 含 `tools`：读取 pending tool calls；`read_file`/`search` 可安全重放；
     有副作用的工具必须存在 **pending 或 recovery-expired** 审批，证明崩溃前尚未放行；
     满足则允许重入工具节点，但工具调用会重新走当前 Permission/审批；
     没有该证据（例如审批已 allowed/allowlisted）⇒ `UnsafeResumeError`，不调用工具；
   - `next` 为空（图已到 END）⇒ 从 checkpoint state 恢复应用记录，**不重新调用模型**；
   - 其他 `next`（如只剩 `model`）⇒ `invoke(None, config)` 继续；
6. 任何新的工具调用仍经过 Tool Layer → Permission → 当前审批；不自动批准；
7. 记录新的 checkpoint 引用和 Turn 终态。

已知限制：

- 若崩溃发生在工具执行中且 LangGraph 尚未写入工具结果，`next` 可能仍为 `tools`；
  只有 pending/recovery-expired 审批才允许重入；已 allowed 或没有审批证据时拒绝恢复，
  不盲目重放。
- 若进程在外部命令完成后、应用写终态事件前被杀，Turn 可能仍是 `running`；
  `recover` 标记 `interrupted`，`resume` 检查 checkpoint/next，不会声称命令未执行。
- 没有 OS 进程存活探测；不要把 `runner_pid` 当作安全证明。

## 7. 替代方案与拒绝理由

| 方案 | 拒绝理由 |
|---|---|
| 只存 JSON 文件 | 并发/唯一性/事务困难，容易出现半写记录 |
| 用 LangGraph checkpoint 当 Session DB | checkpoint 是图状态，不是任务/审批审计；版本耦合 |
| 自动 resume 所有 running Turn | 无法区分崩溃与仍在运行的进程，可能重复副作用 |
| 恢复时自动批准历史 approval | 违反“不得仅凭 checkpoint 自动批准高风险操作” |
| exactly-once 声明 | 当前没有分布式事务/进程墓碑，不能证明 |

## 8. 后果

**正面**

- Session 可查询/列表/加载；
- Turn 状态不可逆，崩溃后可诊断；
- Agent 可从 checkpoint 继续，已完成节点不重跑；
- 审批持久化，恢复必须重新检查权限；
- 取消请求可跨进程记录，进程内 watcher 轮询执行。

**负面 / 限制**

- 新依赖 `langgraph-checkpoint-sqlite` 引入 SQLite 与 msgpack 反序列化面；
  checkpoint DB 必须位于工作区 `.dca` 并保护其权限。
- 版本比较是严格的；升级 LangGraph checkpoint 包后旧 Session 需显式迁移/重建。
- 默认不允许策略变更后恢复，需要人工确认（当前无 CLI flag）。
- 不提供 exactly-once、OS 级进程存活探测或自动重放。

## 9. 验证

见 `TESTING.md` 与 `specs/recovery-and-cancellation.md`。当前：

- `137 passed`，覆盖率 `86%`；
- 覆盖 Session 创建/加载、非法转换、事件 ID、checkpoint 保存/恢复、缺失/损坏/版本不兼容、
  取消、失败、审批持久化、审批等待中进程被杀后恢复、重复请求、并发恢复锁、应用重启、
  工具副作用不重复。
