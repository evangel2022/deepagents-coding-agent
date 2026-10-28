# 任务 006 验收报告 · Session/Turn 持久化、恢复与取消

> 历史验收快照：当时 137 tests / 86%。任务 007 后当前回归为 162 tests / 86%；
> 本报告中的 5 项验收证据仍有效。

- 日期：2026-10-28（Asia/Shanghai）
- 代码版本：`dca 0.2.0`
- Git HEAD：`6883ede`
- 依赖：DeepAgents `0.7.32`、LangGraph `1.2.18`、
  `langgraph-checkpoint-sqlite 3.1.2`
- 测试方式：脚本化 fake model + 真实子进程/SQLite/文件系统；
  自动化验收不调用真实模型，不访问网络

---

## 1. 应用重启后重新加载历史 Session

**结论：PASS**

在两个独立 Python 进程中执行：

```text
进程 A: .acceptance_ws/task006/restart_driver.py create <workspace>
退出码 0
{"session_id":"s-e12cc12fc9c84af4",
 "turn_id":"t-cbd6270a9e184f14",
 "status":"completed",
 "checkpoint_id":"1f1d28da-5132-6338-8005-1aef6791e397"}

进程 B: .acceptance_ws/task006/restart_driver.py load <workspace> \
          s-e12cc12fc9c84af4 t-cbd6270a9e184f14
退出码 0
{"session_id":"s-e12cc12fc9c84af4",
 "turn_id":"t-cbd6270a9e184f14",
 "turn_status":"completed",
 "workspace":"E:\\deepagents-coding-agent\\.acceptance_ws\\task006",
 "checkpoint":"1f1d28da-5132-6338-8005-1aef6791e397",
 "terminal":true,
 "status_ok":true}
```

证据位置：

- `.acceptance_ws/task006/.dca/state.db`
- `.acceptance_ws/task006/.dca/sessions/s-e12cc12fc9c84af4/events.jsonl`
- `.acceptance_ws/task006/.dca/sessions/s-e12cc12fc9c84af4/checkpoints.sqlite`

事件日志共 9 条，含：

```text
session.started -> turn.created -> turn.started -> tool.started
-> tool.completed -> agent.progress -> turn.completed -> session.completed
```

所有事件都有唯一 `event_id`、`session_id`、`turn_id` 和递增 `seq`。

---

## 2. Turn 状态转换、异常和取消记录

**结论：PASS**

实际执行：

```text
pytest tests/unit/test_persistence.py::test_turn_transitions_and_terminal_immutability
pytest tests/integration/test_lifecycle.py::test_persistent_failure_marks_turn_failed
pytest tests/integration/test_lifecycle.py::test_remote_cancel_request_reaches_managed_command
```

结果：全部通过。

已验证：

- `running -> waiting_approval -> running -> completed`；
- 非法转换抛 `IllegalTransition`，原状态保持不变；
- `completed/failed/cancelled` 不可再进入 `running`；
- 失败 Turn 持久化 `error_type=agent_error`，并写 `turn.failed`；
- 远程取消写 `cancel_requested`，运行中的命令被终止；
- 取消写 `tool.exec.cancelled` / `turn.cancelled`；
- 取消不会伪称成功，也不撤销已完成的副作用。

---

## 3. 审批后恢复执行；拒绝后不执行

**结论：PASS**

### 3.1 审批等待中进程被杀 → 恢复后重新审批并执行

真实进程行为：

1. 子进程启动持久化 Session，模型调用 `edit_file`；
2. Tool Layer 请求人工审批，审批 handler 写 marker 后阻塞；
3. 父进程确认 marker 后 `TerminateProcess` 杀死子进程；
4. 新进程执行 `recover_session`：
   - Turn `running -> interrupted`；
   - 旧 approval `pending -> expired`，`source=recovery`；
5. 显式 `resume`：
   - 读取 checkpoint，`next=('tools',)`；
   - 检查 pending tool call `edit_file`；
   - 发现 recovery-expired 审批，允许重入工具节点；
   - 重新走 Permission，**重新请求审批**（不是自动批准）；
   - AllowAll 后执行编辑，再回到模型并完成；
6. 文件实际变为 `hello\nafter-crash\n`，Turn `completed`。

对应测试：

```text
pytest tests/integration/test_lifecycle.py::test_process_killed_during_approval_resumes_and_asks_again
1 passed
```

### 3.2 拒绝不执行

```text
pytest tests/integration/test_lifecycle.py::test_denied_approval_is_persisted_and_not_executed
1 passed
```

断言：

- 审批记录为 `denied`；
- `hello.txt` 保持原内容；
- 被拒绝的编辑没有发生；
- Turn 仍可正常结束（模型收到拒绝结果），但不会执行被拒操作。

---

## 4. checkpoint 恢复不盲目重复外部副作用

**结论：PASS**

```text
pytest tests/integration/test_lifecycle.py::test_agent_resume_does_not_repeat_completed_tool
pytest tests/integration/test_lifecycle.py::test_manager_resumes_interrupted_turn_from_checkpoint
2 passed
```

已验证：

- 已完成工具调用后模型失败，checkpoint 的 `next` 为 `model`；
- `invoke(None, config)` 只继续模型，不重跑已完成的工具；
- 工具调用计数保持 `1`；
- 图停在 `tools` 时：
  - `read_file`/`search` 可安全重放；
  - 有副作用工具必须存在 pending / recovery-expired 审批；
  - 已 allowed 或没有审批证据时抛 `UnsafeResumeError`，不执行工具。

---

## 5. 应用崩溃、恢复失败、并发恢复

**结论：PASS**

实际执行的定向测试：

```text
pytest \
 tests/integration/test_lifecycle.py::test_process_killed_during_approval_resumes_and_asks_again \
 tests/integration/test_lifecycle.py::test_resume_without_checkpoint_fails_closed \
 tests/unit/test_persistence.py::test_checkpoint_missing_and_corrupt \
 tests/unit/test_persistence.py::test_concurrent_duplicate_turn_request_creates_one_turn \
 tests/unit/test_persistence.py::test_concurrent_recovery_only_one_marks_turn \
 tests/unit/test_persistence.py::test_turn_lease_prevents_concurrent_recovery
6 passed
```

覆盖：

- 真实进程在审批等待时被杀；
- checkpoint 缺失/损坏时明确失败，Turn 保持 `interrupted`；
- 并发重复提交只产生一个 Turn；
- 两个恢复者只有一个把 Turn 标为 `interrupted`；
- 同一 Turn 的恢复租约互斥，另一个得到 `RecoveryConflict`。

---

## 汇总

| # | 验收项 | 结果 | 主要证据 |
|---|---|---|---|
| 1 | 应用重启后加载历史 Session | **PASS** | 两个独立进程；`s-e12cc12fc9c84af4 / t-cbd6270a9e184f14` |
| 2 | Turn 转换、异常、取消记录 | **PASS** | 状态机测试、`turn.failed`、`turn.cancelled` |
| 3 | 审批后恢复；拒绝不执行 | **PASS** | 进程被杀 + 重新审批；拒绝不写文件 |
| 4 | checkpoint 不重复副作用 | **PASS** | 工具计数 1；`next=tools` 安全门槛 |
| 5 | 崩溃、恢复失败、并发恢复 | **PASS** | 6 个定向测试全部通过 |

完整回归：

```text
uv run python -m pytest -q
137 passed, 0 skipped, exit 0

uv run python -m coverage run --source=src/dca -m pytest -q
137 passed, exit 0
uv run python -m coverage report --format=total
86

uv run ruff format --check src tests   -> exit 0
uv run ruff check src tests            -> exit 0
uv run mypy src                        -> exit 0
```

## 仍未覆盖/限制

- 真实模型 v0.2 生命周期路径未重新跑；验收使用 fake model + 真实子进程/SQLite/文件系统。
- 没有 OS 进程存活探测；崩溃时仍在运行的子进程可能继续存在。
- 没有 exactly-once 保证；只保证不重复恢复已完成 checkpoint 节点，以及审批未放行时不重放。
- `dca cancel` 是轮询标记，不中断已发出的模型 HTTP 请求。
- 旧 checkpoint 版本升级后可能需要迁移或新建 Session。
