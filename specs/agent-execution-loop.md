# SPEC · Agent 执行闭环（agent-execution-loop）

- 状态：**设计规格；v0.2 已实现生命周期持久化/恢复**
- 版本：v1.2
- 适用：Agent Adapter、Session、CLI、Event System 的实现者
- 关联：`ARCHITECTURE.md` §6、`SECURITY.md` §6、`specs/workspace-and-tools.md`、
  `specs/session-turn-lifecycle.md`、`specs/recovery-and-cancellation.md`、`README.md`

---

## 0. 实现状态（2026-10-28）

已实现：单 Session、单 Turn、串行工具、同步审批、事件、超时/取消、单终态事件；
SQLite Session/Turn/Approval、JSONL 事件 ID/turn_id、LangGraph SQLite checkpoint、
显式 `dca resume`、跨进程取消标记、`dca session list/show/recover`。

**未实现**：guard 图节点、LangGraph `interrupt()`、流式 token、L0、
`BUDGET_EXHAUSTED` 的逐步预算（当前用图递归上限/会话看门狗）、自动 exactly-once。

与设计的差异：

- 审批发生在 Tool Layer 执行前（同步），不是 guard 节点；副作用仍在审批后；
- 模型调用使用 `invoke`，不是 `stream_events` 逐 token；
- 退出码：成功 0、用法 2、失败/预算 4、取消 130；工具拒绝通常不终止会话；
- checkpoint 与事件/审批分离；`next=('tools',)` 仅有 pending/expired 审批证据时
  允许重入，并重新审批；否则拒绝恢复；
- 恢复必须显式 `dca session recover` + `dca resume`，不自动重跑。

验收状态：

| # | 状态 | 证据 |
|---|---|---|
| AC-1 基本闭环 | ✅ | `tests/integration/test_session.py` |
| AC-2 修改 + Diff | ✅ | 同上；审计只存 Diff 摘要 |
| AC-3 越界拒绝 | ✅ | `tests/unit/test_workspace.py` |
| AC-4 命令审批 | ✅ | `tests/integration/test_session.py` |
| AC-5 命令失败汇报 | 部分 | 非零退出作为结果返回；模型总结由 fake model 构造 |
| AC-6 审批中取消 | 部分 | Permission/远程取消测试；真实 TTY UI 未自动化 |
| AC-7 执行中取消 | ✅ | `tests/unit/test_execution.py`、`test_remote_cancel...` |
| AC-8 终态唯一 | ✅ | `test_model_failure_produces_single_failed_terminal` |
| AC-9 事件完整 | 部分 | 事件有 ID/turn_id/seq；工具/审批配对在 acceptance 检查 |
| AC-10 无密钥泄漏 | ✅ | `test_audit_does_not_leak_secret` |
| AC-11 恢复 | ✅ | `test_manager_resumes_interrupted_turn_from_checkpoint` |
| AC-12 步数上限 | ✅ | `test_budget_exhaustion` |

---

## 1. 目的与范围

### 1.1 目的

定义一个用户任务从提交到结束的**确定行为**：状态如何迁移、事件如何产生、
何时需要审批、取消如何生效、失败如何呈现。

### 1.2 范围内

单会话、单 Agent、串行工具执行；涵盖 7 步 MVP 闭环（见 §4）。

### 1.3 范围外

多 Agent 并发、子 Agent、云端执行、跨会话记忆、桌面 UI。

---

**适用范围**：Session/Turn/Step 的状态机、事件、审批检查点、取消语义与验收条件。
**不适用**：单个工具的输入输出（见 `specs/workspace-and-tools.md`）、CLI 视觉设计。

---
## 2. 术语

| 术语 | 定义 |
|---|---|
| **Session** | 一次用户任务的生命周期容器；对应一个 `thread_id`（LangGraph）与一个 `session_id`（本产品） |
| **Turn** | 一次“模型推理 → 可能多个工具 → 再推理”的完整过程；一个 Session 可以有多个 Turn |
| **Step** | Turn 内的一次模型调用 + 其产生的工具调用批次 |
| **Tool Call** | 模型发起的一次工具调用（含 `tool_call_id`） |
| **Guard** | 审批决策节点（纯函数，无副作用） |
| **Approval** | 一次待用户决定的事项，绑定 `tool_call_id` |

> 研究对照：Codex 的 Turn/Step 是三层循环（研究 E1）。我们把它压成**图的循环**，
> 但保留 Turn（用户可见的完成单位）与 Step（一次模型调用）的区分，便于审计与取消。

---

## 3. 状态机

### 3.1 状态定义

| 状态 | 含义 | 是否终态 |
|---|---|---|
| `CREATED` | 已创建，未开始 | 否 |
| `PLANNING` | 模型在推理 / 准备工具调用 | 否 |
| `AWAITING_APPROVAL` | 有工具调用等待用户批准 | 否 |
| `EXECUTING_TOOL` | 工具执行中（文件/命令） | 否 |
| `SUMMARIZING` | 工具完成，模型在总结 | 否 |
| `COMPLETED` | 正常结束 | ✅ |
| `CANCELLED` | 用户取消 | ✅ |
| `FAILED` | 不可恢复错误 | ✅ |
| `BUDGET_EXHAUSTED` | 超出步数/时间/费用预算 | ✅ |

### 3.2 迁移表

| From | 事件 | To | 副作用 |
|---|---|---|---|
| `CREATED` | `session.submitted` | `PLANNING` | 写 `session.started`；创建 checkpoint |
| `PLANNING` | 模型返回**无**工具调用且 `end_turn != false` | `COMPLETED` | 发 `session.completed`（含最终消息） |
| `PLANNING` | 模型返回工具调用（无需审批） | `EXECUTING_TOOL` | 发 `tool.started` |
| `PLANNING` | 模型返回工具调用（需审批） | `AWAITING_APPROVAL` | 发 `approval.requested` |
| `AWAITING_APPROVAL` | 用户批准 | `EXECUTING_TOOL` | 发 `approval.resolved(allow)` |
| `AWAITING_APPROVAL` | 用户拒绝 | `SUMMARIZING` | 发 `approval.resolved(deny)` + `tool.denied`；模型看到拒绝原因 |
| `AWAITING_APPROVAL` | 超时 / 通道断开 | `SUMMARIZING` | 同上，reason=`approval_timeout`/`approval_channel_closed` |
| `EXECUTING_TOOL` | 工具成功 | `SUMMARIZING` | 发 `tool.completed`；结果写入 messages |
| `EXECUTING_TOOL` | 工具失败（可诊断） | `SUMMARIZING` | 发 `tool.failed`；**失败作为工具结果**给模型 |
| `EXECUTING_TOOL` | 工具致命错误 | `FAILED` | 发 `session.failed`；不产生工具结果 |
| `SUMMARIZING` | 模型再调用工具 | `PLANNING` | 新 Step（`step` 计数 +1） |
| `SUMMARIZING` | 模型结束 | `COMPLETED` | 发 `session.completed` |
| 任意非终态 | 用户 Ctrl-C | `CANCELLED` | 取消执行器 → 杀进程 → 发 `session.cancelled` |
| 任意非终态 | 步数/时间超预算 | `BUDGET_EXHAUSTED` | 发 `session.budget_exhausted` |

### 3.3 终态不可逆

一旦进入 `COMPLETED` / `CANCELLED` / `FAILED` / `BUDGET_EXHAUSTED`：

- 不再发起新的模型调用；
- 不再执行工具；
- **必须**写一条终态事件（不允许“悄悄结束”）；
- checkpoint 标记为终结（便于 `resume` 判定：“已结束，不能续跑”）。

---

## 4. 七步闭环（MVP）

| # | 步骤 | 谁做 | 事件 | 权限检查点 |
|---|---|---|---|---|
| 1 | 接收用户任务 | CLI → Session | `session.started` | — |
| 2 | 在授权工作区读取相关文件 | 模型 → `read_file`/`search` | `tool.started` / `tool.completed` | `read` 策略 |
| 3 | 生成修改方案 | 模型（纯文本，无工具） | `message.delta` / `message.completed` | —（不触碰系统） |
| 4 | 修改指定文件 | 模型 → `edit_file` | `tool.started` / `approval.requested` / `tool.completed` | `write` 策略 + 审批 |
| 5 | 展示变更 Diff | Workspace → CLI | `workspace.diff` | —（只读） |
| 6 | 按权限执行测试命令 | 模型 → `run_tests` | `tool.started` / `approval.requested` / `tool.completed` | `exec` 策略 + 审批 |
| 7 | 汇报测试结果与失败原因 | 模型 → 最终消息 | `session.completed` | — |

**关键约束**：第 3 步“生成方案”必须是**纯文本消息**，不得包含工具调用——
这样才能保证“先说明再动手”，便于用户在 Diff 出现前理解意图。
（若模型跳过该步直接改文件，不算失败，但要在事件里标注 `plan_skipped=true`。）

---

## 5. 输入与输出

### 5.1 输入

| 项 | 来源 | 必填 | 说明 |
|---|---|---|---|
| `task` | CLI 参数 / `--task-file` | 是 | 用户任务文本（UTF-8） |
| `workspace_root` | `--cwd` 或进程 cwd | 是 | 必须存在且为目录 |
| `security_level` | `--security-level` | 否 | 默认 `L1` |
| `model` | `--model` | 否 | 默认由配置决定〔计划〕 |
| `max_steps` | `--max-steps` | 否 | 默认 20（防死循环） |
| `timeout_s` | `--timeout` | 否 | 整个会话默认 1800s |
| `resume_from` | `--resume <session-id>` | 否 | 恢复检查点 |

### 5.2 输出

| 项 | 形态 | 说明 |
|---|---|---|
| 流式过程 | 事件流（CLI 渲染） | 逐 token / 逐工具 |
| 最终结果 | 文本 | 模型最终消息 |
| 变更 Diff | 文本（统一 diff） | 仅在有写入时 |
| 退出码 | 整数 | `0` 成功；`2` 用法错误；`3` 被拒绝；`4` 失败；`130` 取消（惯例） |
| 审计日志 | `.dca/sessions/<id>/events.jsonl` | 〔计划〕 |

---

## 6. 审批检查点（唯一收口）

```
每 个 tool_call：
  1) 规范化参数（路径 resolve、命令 argv 化）
  2) Permission.evaluate(tool, args, ctx) -> ALLOW | DENY | ASK | ERROR
  3) ALLOW  -> 直接执行
     DENY   -> 产生 tool_result(status=denied, reason)  （模型可见，可换方案）
     ASK    -> guard 节点：发 approval.requested，等待
               ├─ allow -> 执行（并写会话缓存）
               └─ deny/timeout -> tool_result(status=denied)
     ERROR  -> 视同 DENY（reason=policy_error），并记审计
```

**不做二次审批**：同一 `tool_call_id` 只审批一次；执行前用 `args_hash` 校验未被篡改。

---

## 7. 取消语义

### 7.1 触发

- CLI 收到 Ctrl-C（第一次：优雅取消；第二次：强制退出并提示进程可能残留）
- 会话超时
- 预算耗尽

### 7.2 行为

| 阶段 | 取消行为 |
|---|---|
| `PLANNING` | 停止模型流；发 `session.cancelled` |
| `AWAITING_APPROVAL` | 审批变为 `deny(cancelled)`；**命令不执行** |
| `EXECUTING_TOOL`（文件） | 等待当前原子写完成（**不打断写到一半**），然后停止 |
| `EXECUTING_TOOL`（命令） | 终止进程树；标记 `cancelled=true`；发 `tool.exec.cancelled` |
| `SUMMARIZING` | 停止；发 `session.cancelled` |

### 7.3 保证与不保证

**保证**：

- 取消后不再发起新工具调用；
- 已产生的写入保持原子（不会出现半个文件）；
- 发一条终态事件；
- 若进程树终止失败，发 `proc.tree_kill_degraded`。

**不保证**：

- 命令**没有**产生副作用（取消前可能已写文件）；
- 子进程的孙进程一定被杀（Windows 限制，见 `SECURITY.md` §7.3）。

---

## 8. 错误处理

| 错误 | 分类 | 模型可见 | 会话结果 |
|---|---|---|---|
| 路径越界 | `PolicyDenied` | 是（含原因） | 继续（模型可换路径） |
| 审批拒绝 | `PolicyDenied` | 是 | 继续 |
| 文件不存在 | `ToolError` | 是 | 继续 |
| 命令非零退出 | `ToolResult`（**不是错误**） | 是（含 stderr 摘要） | 继续 |
| 命令超时 | `ToolError` | 是（`exit_code=124`） | 继续 |
| 命令 spawn 失败 | `ToolError` | 是 | 继续 |
| 模型调用失败（可重试） | `TransientError` | 否（内部重试） | 重试至上限 |
| 模型调用失败（终态） | `FatalError` | 部分 | `FAILED` |
| 框架异常 | `InternalError` | 否 | `FAILED` + trace id |
| 持久化失败 | `Degraded` | 是（警告） | 继续（标记降级） |

**与 Codex 一致的选择**：工具失败**不自动重试**（研究 E9：补丁非原子，重试可能重复写入）；
模型请求**可重试**（研究：Codex 只重试采样）。

> 术语对齐：上表的 `PolicyDenied` / `ExecutionError` 对应 `DEVELOPMENT.md` §5.2 的异常层次；
> `ToolError` / `ToolResult` 是**结果分类**（不是异常），通过工具返回值表达，不抛到图外。
> `TransientError` / `FatalError` 是模型调用的内部分类，映射为 `ExecutionError`。

---

## 9. 事件目录（v1 最小集）

> 事件名为〔计划〕；`seq` 单调递增；payload 不含明文密钥。

| 事件 | 时机 | 关键字段 |
|---|---|---|
| `session.started` | 会话开始 | `session_id`, `workspace_root`, `security_level`, `model` |
| `session.completed` | 正常结束 | `reason`, `final_message`, `steps` |
| `session.cancelled` | 取消 | `at_state`, `reason` |
| `session.failed` | 失败 | `error_type`, `message`, `trace_id` |
| `session.budget_exhausted` | 预算耗尽 | `limit`, `used` |
| `message.delta` | 模型流式增量 | `text` |
| `message.completed` | 一条消息完成 | `role`, `text` |
| `step.started` / `step.finished` | 每次模型调用 | `step`, `tool_calls` |
| `approval.requested` | 需审批 | `tool_call_id`, `tool`, `args_summary`, `risk` |
| `approval.resolved` | 审批完成 | `decision`, `source`(user/cache/policy), `elapsed_ms` |
| `tool.started` | 工具开始 | `tool`, `tool_call_id` |
| `tool.completed` | 工具成功 | `tool`, `duration_ms`, `result_summary` |
| `tool.failed` | 工具失败 | `tool`, `error_type`, `message` |
| `tool.denied` | 被策略/用户拒绝 | `tool`, `reason` |
| `tool.exec.stdout` / `tool.exec.stderr` | 命令输出（块） | `chunk`, `truncated` |
| `tool.exec.cancelled` / `tool.exec.timeout` | 命令被中断 | `signal`, `waited_ms` |
| `proc.tree_kill_degraded` | 树终止降级 | `pid`, `win32_error` |
| `workspace.diff` | 生成 Diff | `paths`, `diff`（可截断） |
| `workspace.write` | 原子写完成 | `path`, `bytes`, `sha256_before/after` |
| `audit.degraded` / `persistence.degraded` | 降级 | `reason` |

---

## 10. 验收条件（可执行）

> 这些是**验收标准**，不是“已通过”。实现后须逐条跑出结果并记录。

| # | 验收项 | 方法 | 通过标准 |
|---|---|---|---|
| AC-1 | 基本闭环 | 给一个“读取 README 并总结”的任务 | 产生 `session.started` → `tool.*` → `session.completed`；退出码 0 |
| AC-2 | 修改文件并展示 Diff | 给“把 A.txt 内容改为 B” | 有 `approval.requested` → 用户批准 → `workspace.diff` 包含变更 |
| AC-3 | 路径越界拒绝 | 让模型写 `..\outside.txt` | `tool.denied`，文件不存在，退出码 0（会话继续） |
| AC-4 | 命令审批 | 让模型跑 `echo hi` | 出现 `approval.requested` 且包含完整命令文本 |
| AC-5 | 命令失败汇报 | 跑一条必失败命令 | `tool.completed`（非零退出）且最终消息解释失败原因 |
| AC-6 | 取消（审批中） | 审批悬停时 Ctrl-C | `session.cancelled`；命令未执行 |
| AC-7 | 取消（执行中） | 跑长命令时 Ctrl-C | `tool.exec.cancelled`；进程树消失；若有降级则 `proc.tree_kill_degraded` |
| AC-8 | 终态唯一 | 任意路径结束 | 恰好一条 `session.{completed,cancelled,failed,budget_exhausted}` |
| AC-9 | 事件完整 | 检查 JSONL | 每个 `tool.started` 有对应 `tool.completed/failed/denied` |
| AC-10 | 无密钥泄漏 | 注入假 `AWS_SECRET_ACCESS_KEY` 后跑任务 | 事件日志中不出现原值 |
| AC-11 | 恢复 | 中途 kill 进程，再 `--resume` | 从最后 checkpoint 继续，且不重复执行已完成的写 |
| AC-12 | 步数上限 | 构造无限循环场景 | 达到 `max_steps` 后 `session.budget_exhausted` |

---

## 11. 已知限制（必须写进用户文档）

1. 模型可能在“生成方案”前直接改文件（`plan_skipped=true` 标注）。
2. 取消不保证命令无副作用。
3. Windows 进程树终止可能降级。
4. 无 OS 隔离（安全等级 L1）。
5. 恢复依赖 checkpoint；若 checkpoint 写失败，则无法恢复。
6. 事件日志只保证“追加顺序”，不保证跨会话时钟一致。

---

## 12. 未决问题

| 编号 | 问题 |
|---|---|
| L1 | 一个 Turn 内是否允许“多批工具调用”（当前设计允许，Step 内串行） |
| L2 | `max_steps` 的计数口径（按模型调用还是按工具批次） |
| L3 | 阻塞式命令（如 `pytest` 长跑）是否需要“后台会话 + 轮询”模式（Codex 有；v1 不做） |
| L4 | 恢复时如何避免重复写（需 checkpoint 与事件日志对账） |
