# 任务 010 验收报告 · CLI 端到端

- 日期：2026-10-28
- 仓库：`E:\deepagents-coding-agent`
- 起始 HEAD：`c68ce6a`
- 起始状态：Task 008/009 的修改仍未提交；未 reset/stash/checkout/commit
- 环境：Windows、Python 3.12.13、DeepAgents 0.7.32、LangGraph 1.2.18
- 模型：**ScriptedModel 测试替身**；真实模型端到端未验证

最终实际结果：

```text
uv run python -m pytest -q
236 passed, 0 skipped, 8 warnings, exit 0

uv run python -m coverage run --source=src/dca -m pytest -q
236 passed, exit 0
coverage total: 87

uv run ruff format --check src tests   -> exit 0
uv run ruff check src tests            -> exit 0
uv run mypy src                        -> 0 issues, 57 source files

```

8 个 warning 来自 pytest 在 Windows 临时目录清理 `pytest-cache-files-*` 时的
`PermissionError`；不是测试失败或 skip，也不改变 236 passed 的结果。

---

## 1. 实际仓库勘察

| 项 | 实际状态 | 证据 |
|---|---|---|
| CLI 入口 | `dca` / `src/dca/cli/main.py` | `dca --help` 显示 `run/change/resume/cancel/session/doctor` |
| Agent 初始化 | `AgentAdapter._build` → `create_deep_agent` | `src/dca/agent/adapter.py:176` |
| 工具装配 | `build_tools` + ToolNode 白名单 | `src/dca/tools/registry.py:64`、adapter 校验 |
| 文件后端 | 自定义 Tool Layer + `WorkspaceService` | 不使用 `LocalShellBackend` |
| 代码检索/上下文 | `CodebaseService` + `codebase` 工具 | Task 007 测试 |
| 任务计划 | `TaskPlanner` | `src/dca/workflow/planner.py` |
| 修改/Diff | `edit_file` + `ChangeSetManager` | `src/dca/workflow/changeset.py` |
| 测试执行 | `VerificationRunner` → Tool Layer → `ExecutionService` | `src/dca/workflow/verification.py` |
| 权限/审批 | `PermissionService` + `ApprovalHandler` | `src/dca/services/permission.py` |
| 会话/审计 | `TaskSessionManager`、SQLite、JSONL | `src/dca/session/manager.py`、`persistence/` |
| 执行隔离 | **无 OS 隔离** | `ExecutionService` 宿主机进程；`requires_isolation` fail-closed |
| MCP | **未接入** | 无 MCP 注册代码 |
| 真实模型 e2e | **未验证** | 无 API key |

---

## 2. 最小端到端任务

测试工作区由 `tests/e2e/test_task010_acceptance.py` 创建，位于 pytest 临时目录，
不触碰真实仓库：

```text
calc_demo/
  calc.py                    # return a - b  # deliberate bug
  tests/test_calc.py         # add(2, 3) == 5，基线失败
  tests/test_acceptance.py   # add(10, 7) == 17，独立验收
  pyproject.toml             # pytest pythonpath/testpaths，禁用 cacheprovider
```

基线命令：

```text
python -m pytest -q
```

实际结果：**exit != 0**（测试内断言失败确实存在）。

Agent 任务：

> fix the calculator addition bug

执行：

```text
dca change "fix the calculator addition bug" \
  --cwd <calc_demo> \
  --allow-file calc.py \
  --max-repairs 0 \
  --non-interactive
```

ScriptedModel 的实际动作序列：

1. `read_file("calc.py")`
2. `read_file("tests/test_calc.py")`
3. `edit_file("calc.py", replace, "return a - b  # deliberate bug",
   "return a + b  # fixed")`
4. final message

真实工具、真实原子写、真实 Diff、真实 pytest。

---

## 3. 实际结果

CLI exit code：`0`。

`ExecutionReport`（JSON）关键字段：

| 字段 | 实际值 |
|---|---|
| `status` | `passed` |
| `passed` | `true` |
| `plan.changes[0].path` | `calc.py` |
| `plan.changes[0].evidence` | 非空，来自实际文件上下文 |
| `changes.changes[0].path` | `calc.py` |
| `changes.changes[0].planned` | `true` |
| `changes.changes[0].diff` | 含 `+    return a + b  # fixed` |
| `verification[0].status` | `passed` |
| `verification[0].exit_code` | `0` |
| `verification[0].argv` | `python -m pytest -q`（实际发现的命令） |
| progress stderr | `planning/planned/modifying/reviewing/verifying/completed` |

独立验收：

```text
python -m pytest -q tests/test_acceptance.py
```

实际结果：**exit 0**，`tests/test_acceptance.py` 通过。

没有修改业务仓库来制造失败；测试工作区是独立的。

---

## 4. CLI 状态与中断

`dca change` 现在向 stderr 输出：

```text
[workflow] planning: analyzing task and repository
[workflow] planned: plan created
[workflow] modifying: running agent with write scope
[workflow] reviewing: reviewing actual diff
[workflow] verifying: running verification commands
[workflow] completed: passed
```

失败/取消/审批/修复阶段分别为 `failed`、`cancelled`、`waiting_approval`、
`repairing`、`error`。`--quiet` 关闭阶段输出，但保留最终 JSON。

取消：`CodeChangeWorkflow` 将 Agent 的 `SessionStatus.CANCELLED` 映射为
`WorkflowStatus.CANCELLED`，CLI 返回 130，且 `passed=false`。

中断恢复：Session/Turn 的 checkpoint/resume 已有测试；**workflow 级别的
`dca change` 断点续跑未实现**。中断后不能自动重放外部测试命令；报告不会把未完成
的修复伪装成成功。恢复时必须区分 Agent checkpoint、文件 Diff、测试结果和外部副作用，
目前只支持 Turn 级恢复，不支持整个 workflow 恢复。

---

## 5. 失败/异常场景

| # | 场景 | 测试/结果 |
|---|---|---|
| 1 | 用户输入为空 | `test_task010_failures.py::test_empty_task...`，exit 2 |
| 2 | 工作区不存在 | 同上，exit 2 |
| 3 | 不是有效项目目录 | 空项目无法规划，CLI exit 4 |
| 4 | 源码检索无结果 | 空项目 `TaskPlanner` 抛 `empty_plan`，CLI 失败 |
| 5 | 模型请求失败/超时 | 既有 `test_failed_agent_never_reports_success`、session timeout 测试 |
| 6 | 模型返回非预期工具调用 | 新 `test_unknown_tool_call_is_reported_as_failure`，exit 4，目标未变 |
| 7 | 工具权限拒绝 | 既有 workflow scope 测试；新 denied-write 测试 |
| 8 | 人工审批被拒绝 | 新 `test_denied_write_is_not_executed`，exit 4，文件保持原样 |
| 9 | 文件写入失败 | 既有 stale-hash/atomic-write 测试（Workspace 层） |
| 10 | Diff 审查发现问题 | 既有 `test_diff_reviewer_detects_unplanned_change` |
| 11 | 测试失败 | 新 `test_real_test_failure_is_reported_as_failure`，真实 pytest exit != 0 |
| 12 | 自动修复达到上限 | 既有 `test_repair_controller_respects_max_attempts` |
| 13 | 用户取消任务 | 新 `test_cancelled_agent_reports_cancelled_and_progress`；CLI 130 |
| 14 | 执行后端不可用 | 既有 `test_requires_isolation_fails_closed` |
| 15 | 中断后再次启动 | 既有 Turn resume 测试；workflow 级恢复未实现（明确限制） |
| 16 | 工作区原有用户修改 | 既有 dirty-target 测试；不覆盖、不 stash |
| 17 | 测试输出超限 | 既有 `test_output_truncation` |
| 18 | 最终报告生成失败 | **未测试/未实现注入点**；`ExecutionReport` 是本地 dataclass，没有失败注入 |

不是所有 18 项都有独立 CLI 级测试；第 5/9/10/12/15/17 项由底层测试覆盖，
不应说成“CLI 端到端全测过”。

---

## 6. 验收判断

| 验收条件 | 结论 |
|---|---|
| 用户通过 CLI 提交任务 | **通过**（`dca change`） |
| 定位真实源码和测试 | **通过**（真实 read_file + plan evidence） |
| 计划与修改范围一致 | **通过**（`plan.changes[0].path == changes[0].path == calc.py`） |
| 修改受权限控制 | **通过**（Permission + write scope） |
| 真实 Diff 可审查 | **通过**（实际 unified diff） |
| 测试通过真实命令执行 | **通过**（自动发现 `python -m pytest -q`，exit 0） |
| 失败后可修复或明确停止 | **通过（离线）**；修复测试使用受控验证/Agent |
| 修复次数上限 | **通过**（0..3） |
| 用户原有修改保护 | **通过**（dirty 检测测试） |
| 最终报告反映真实结果 | **通过**（report JSON + 实际 exit code） |
| 关键安全测试通过 | **通过**（Task 009 测试） |
| 未验证能力明确列出 | **通过**（本文件/README） |

**MVP 离线编排验收：通过。**

**不能声称：**

- 真实模型端到端已通过；
- workflow 级中断恢复已完成；
- 最终报告失败注入已覆盖；
- OS/网络级执行隔离已完成；
- 全部 18 个失败场景都有独立 CLI 测试。

---

## 7. 变更文件

- `src/dca/workflow/models.py`：`WorkflowStage` / `WorkflowProgress` / `CANCELLED`
- `src/dca/workflow/service.py`：阶段进度、取消映射、最终状态
- `src/dca/cli/main.py`：stderr 阶段输出、`CANCELLED` exit 130
- `src/dca/workflow/__init__.py`：导出
- `tests/e2e/test_task010_acceptance.py`
- `tests/e2e/test_task010_failures.py`
- `tests/unit/test_workflow.py`：取消/进度测试
- `README.md`、`TESTING.md`、`docs/CODE_CHANGE_WORKFLOW.md`、
  `specs/code-change-workflow.md`：状态与验收说明
- 保留 Task 008/009 的所有修改；没有提交 Git。
