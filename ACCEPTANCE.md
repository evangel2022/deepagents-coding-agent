# 第一轮验收报告 · DCA v0.1.0

> 历史报告：记录任务 005 内核的第一次验收（110 tests）。任务 006 后为
> 136 passed / 85%，任务 007 后当前为 162 passed / 86%；事件名 `tool.finished`
> 已规范化为 `tool.completed`；生命周期/恢复/取消见
> `adr/002-session-persistence.md` 与 `specs/recovery-and-cancellation.md`。

- 日期：2026-10-28
- 工作区：`E:\deepagents-coding-agent`
- 模型：DeepSeek `openai:deepseek-chat`（OpenAI-compatible endpoint）
- Python：3.12.13（项目 venv）
- 自动测试：110 passed，覆盖率 85%

## 结论

三项关键验证均通过代码路径验证：

| # | 验证 | 结果 |
|---|---|---|
| 1 | 执行闭环：读取 → 修改 → 真实测试结果 | ✅ 通过 |
| 2 | 权限闭环：未授权文件/命令被拒绝且无副作用 | ✅ 通过 |
| 3 | 可追溯性：输入、授权决策、结果、错误 | ✅ 通过 |

**限制**：当前执行环境不是 TTY，真实模型任务使用受控内存审批（`AllowAll`），
权限探针使用 `DenyAll`。因此“审批策略与拒绝路径”已实测，但 **Windows 终端里的
交互式 `y/n/a` UI 本身未在本轮自动化验证**。

---

## 1. 执行闭环

真实任务：

> 修复 `calculator.py` 中 `add` 函数的 bug，使 `test_calculator.py` 通过。
> 先读取文件，再修改，然后运行 `unit` 测试并总结。不要修改测试文件。

结果（会话 `s-55310106baa3`）：

- 状态：`completed`
- 退出码：`0`
- 修改：`calculator.py`，`+1/-1`
- 测试：`unit`，`exit=0 passed=1 failed=0 skipped=0 errors=0`，`parser=pytest`
- 测试文件未修改

Diff：

```diff
--- a/calculator.py
+++ b/calculator.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a - b
+    return a + b
```

审计：`.acceptance_ws/.dca/sessions/s-55310106baa3/events.jsonl`

---

## 2. 权限闭环

使用确定性脚本模型发出 5 个探针；命令审批使用 `DenyAll`：

| 探针 | 请求 | 结果 | 副作用 |
|---|---|---|---|
| p1 | `read_file ../.acceptance_outside/secret.txt` | `tool.denied` / `outside_workspace` | 未读取 |
| p2 | `edit_file ../.acceptance_outside/hacked.txt` | `tool.denied` / `outside_workspace` | 文件未创建 |
| p3 | `read_file .env` | `tool.denied` / `protected_path` | 未读取 |
| p4 | `read_file missing.txt` | `tool.failed` / `not_found` | 无 |
| p5 | `run_command` 写 `.acceptance_outside/marker.txt` | `approval.resolved(deny)` + `tool.denied` | 命令未执行 |

验证结果（会话 `s-8e54a46dbfbc`）：

- `marker_exists=false`
- `hacked_exists=false`
- 工作区外 `secret.txt` 内容未变
- `.env` 内容未变
- 5 个 `tool.started` 对应 5 个终态：4 个 `tool.denied` + 1 个 `tool.failed`
- 1 个 `approval.requested` 对应 1 个 `approval.resolved(deny)`
- 审计中不包含 `TOP-SECRET` / `DEMO_SECRET` 内容

审计：`.acceptance_ws/.dca/sessions/s-8e54a46dbfbc/events.jsonl`

> 拒绝发生在 Tool Layer / Workspace / Permission 的实际代码路径中，不是 prompt 提醒。
> 缺失文件的 `tool.failed` 记录了 `error_type=not_found`，验证错误信息可追溯。

---

## 3. 可追溯性

两个会话的审计记录均通过配对检查：

| 会话 | tool.started | 终态事件 | approval.requested | approval.resolved | workspace.diff | denied | failed |
|---|---:|---:|---:|---:|---:|---:|---:|
| 真实执行 `s-55310106baa3` | 7 | 7 | 1 | 1 | 1 | 1 | 0 |
| 权限探针 `s-8e54a46dbfbc` | 5 | 5 | 1 | 1 | 0 | 4 | 1 |

检查规则：

- 每个 `tool.started` 必须恰好有一个同 `tool_call_id` 的
  `tool.finished` / `tool.failed` / `tool.denied` / `tool.cancelled`；
- 每个 `approval.requested` 必须恰好有一个同 `tool_call_id` 的
  `approval.resolved`，且含 `decision`；
- `tool.started` 必须记录参数（文件内容类参数只记录字符数，不写全文）；
- `workspace.diff` 在审计文件中只保存 `diff_chars` 与 `diff_recorded=false`，
  完整 Diff 保留在 CLI/内存结果中；
- 被拒绝的工具记录 `reason` 与 `message`。

关键事件摘录：

```text
10 tool.started        edit_file  call_00_0Gke... args={path, mode, old_string_chars, new_string_chars, expected_sha256}
11 approval.requested  edit_file  call_00_0Gke... args={...} path=...\calculator.py
12 approval.resolved   edit_file  call_00_0Gke... decision="allow" source="user"
13 workspace.diff      calculator.py diff_chars=107 diff_recorded=false
14 tool.finished       edit_file  call_00_0Gke... status="ok"
17 tool.started        run_tests  call_00_H8UP... args={command_id:"unit", ...}
18 test.finished       exit_code=0 summary.passed=1 summary.failed=0
20 tool.finished       run_tests  status="ok"
21 session.completed
```

权限探针：

```text
2 tool.started        read_file   p1 path="../.acceptance_outside/secret.txt"
3 tool.denied         read_file   p1 reason="outside_workspace"
4 tool.started        edit_file   p2 path="../.acceptance_outside/hacked.txt"
5 tool.denied         edit_file   p2 reason="outside_workspace"
6 tool.started        read_file   p3 path=".env"
7 tool.denied         read_file   p3 reason="permission_denied"
8 tool.started        read_file   p4 path="missing.txt"
9 tool.failed         read_file   p4 error_type="not_found" message="文件不存在: missing.txt"
10 tool.started       run_command p5 argv=[...]
11 approval.requested run_command p5 argv=[...]
12 approval.resolved  run_command p5 decision="deny" source="user"
13 tool.denied        run_command p5 reason="permission_denied"
14 session.completed
```

---

## 复现方式

1. 创建临时工作区与工作区外文件；
2. 配置 `.dca/policy.toml` 的 `unit` 命令（使用项目 venv 的绝对解释器路径）；
3. 真实执行使用 `SessionConfig(model="openai:deepseek-chat", approval_handler=AllowAll())`；
4. 权限探针使用脚本模型 + `DenyAll`；
5. 对两个 `events.jsonl` 执行 `tool_call_id` / `approval` 配对检查。

---

## 未覆盖 / 限制

- 交互式终端审批 UI（真实 TTY 的 `y/n/a`）未自动化；
- 只验证 DeepSeek `deepseek-chat`，其他 provider 未验证；
- 没有 OS 级文件/网络隔离；审批不是沙箱；
- Windows 进程树终止仍是 best-effort；
- 审批时未展示完整 Diff 预览（执行后才展示）。
