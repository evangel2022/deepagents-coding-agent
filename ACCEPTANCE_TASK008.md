# 任务 008 验收报告 · 代码修改与验证闭环

- 日期：2026-10-28
- 仓库：`E:\deepagents-coding-agent`
- 起始 HEAD：`c68ce6a`（开始任务时工作区干净）
- 环境：Python 3.12.13、DeepAgents 0.7.32、LangGraph 1.2.18
- 模型：环境没有可用的真实模型 key；自动测试使用 ScriptedModel + 真实文件系统/子进程
- 结论：**离线核心闭环通过；真实模型端到端未验证**

---

## 1. 已实现

| 能力 | 实现 |
|---|---|
| 任务计划 | `TaskPlanner` 输出 goal/constraints/changes/evidence/risk/verification/approvals |
| 证据收集 | `EvidenceCollector`，来源 path/line/snippet |
| 范围与脏文件 | `ChangeSetManager`：Git status、SHA-256 基线、allowed files、dirty target 拒绝 |
| 受控写入 | `edit_file` 前的 `ToolContext.write_scope` |
| Diff 审查 | `DiffReviewer`，范围/删除/秘密/shell=True/eval/exec/大 Diff/缺测试 |
| 真实验证 | `VerificationRunner`，显式 argv、exit code、stdout/stderr、实测耗时、超时 |
| 有限修复 | `RepairController`，最多 3 次，无变化/无进展/异常停止 |
| 验收报告 | `ExecutionReport`，包含 plan/changes/review/verification/repair/unexecuted |
| CLI | `dca change` |
| 文档 | `specs/code-change-workflow.md`、`docs/CODE_CHANGE_WORKFLOW.md` |

没有新建重复的 LangGraph 状态机；工作流是 Session 之上的编排层。验证执行通过
`dca.tools.process` 的 Tool Layer 桥调用现有 `ExecutionService`。

---

## 2. 14 类测试

`tests/unit/test_workflow.py` 覆盖：

1. 计划包含需求/范围/验证条件 — `test_plan_contains_requirements_scope_and_verification`
2. 计划阶段不修改文件 — `test_plan_phase_does_not_modify_files`
3. 范围外文件不能静默修改 — `test_change_scope_blocks_unplanned_file`、`test_workflow_tool_scope_blocks_outside_file`
4. 工作区外路径拒绝 — `test_change_scope_rejects_outside_and_symlink`
5. symlink/junction/路径穿越 — 同上（Windows junction fallback）
6. 已有用户修改不覆盖 — `test_dirty_target_is_not_overwritten`、`test_real_git_dirty_target_is_detected`
7. Diff 审查发现无关改动 — `test_diff_reviewer_detects_unplanned_change`
8. 失败测试保留真实结果 — `test_verification_runner_keeps_real_failure`
9. 修复不超过最大轮次 — `test_repair_controller_respects_max_attempts`
10. 连续无进展停止 — `test_repair_controller_stops_when_no_progress`
11. 高风险进入人工确认 — `test_high_risk_requires_approval`
12. 未执行不标记通过 — `test_workflow_does_not_mark_unexecuted_verification_as_passed`
13. Windows path/exit/timeout — real subprocess tests in `test_verification_runner_keeps_real_failure` 与 `test_verification_timeout_is_recorded`
14. 失败/中断模型不报告成功 — `test_failed_agent_never_reports_success`

另外：

- `test_workflow.py::test_workflow_repair_loop_uses_real_verification`：真实文件修改 + 注入验证失败/成功，修复一次后通过；
- `test_workflow.py::test_diff_reviewer_reports_real_added_line_for_secret`：行号来自实际 Diff；
- `tests/e2e/test_cli.py::test_cli_change_runs_plan_diff_verification_loop`：CLI 闭环。

### 实际执行

```text
uv run python -m pytest -q
277 passed, 0 skipped, exit 0

uv run python -m coverage run --source=src/dca -m pytest -q
277 passed, exit 0
uv run python -m coverage report --format=total
86

uv run ruff format --check src tests   -> exit 0
uv run ruff check src tests            -> exit 0
uv run mypy src                        -> 0 issues, 50 source files
```

---

## 3. 实际 CLI 闭环

测试使用临时工作区、ScriptedModel、真实 `edit_file` 和真实 `python -c` 验证命令：

```powershell
dca change "change hello" `
  --cwd <tmp_workspace> `
  --allow-file hello.txt `
  --verify-command "<python> -c print(1)" `
  --max-repairs 0 `
  --non-interactive
```

实际结果：exit 0，JSON `passed=true`，`hello.txt` 由 `world` 变为 `changed`。

真实 CLI 没有使用真实模型；`ScriptedModel` 只提供预先定义的 tool call，不代表 LLM
自主规划能力。

---

## 4. 未验证 / 未完成

| 项 | 状态 |
|---|---|
| 真实模型端到端 | **未验证**：无 API key |
| 真实 pytest 修复闭环（修改测试代码后重跑） | **未验证**：修复测试使用注入的验证结果 |
| LLM 生成任务计划 | **未实现**：TaskPlanner 是确定性 Context + 规则 |
| AST/调用图 | **未实现**：文本符号 |
| 跨文件事务/自动回滚 | **未实现** |
| 基线后外部并发写入检测 | **未实现**（无文件锁/OS 隔离） |
| exactly-once | **不承诺**；重试/外部命令可能重复副作用 |
| 非 pytest 自动验证发现 | **未实现**；需显式 `--verify-command` |
| 自动 commit/push | **未实现**，也未执行 |
| 真实 OS 沙箱 | **未实现** |

---

## 5. 安全与用户修改保护

- 目标 dirty 时不覆盖；不执行 stash/checkout/reset/clean；
- `ChangeSetManager` 通过真实 Git status 验证 dirty（测试实际初始化 Git 仓库）；
- `edit_file` scope 守卫在 Permission 之前；
- 越界/symlink 由 `WorkspaceService.resolve` 拒绝；
- 高风险计划在 Agent 前停止，除非显式 `--human-approved`；
- 验证命令 argv-only，不使用 shell；
- 报告不会把没有执行的命令标为通过。

---

## 6. 验收判断

**离线实现与测试：通过。**

满足的验收点：

- 计划 → 修改 → 实际 Diff → 审查 → 真实验证 → 有限修复 → 报告；
- 关键安全边界有自动化测试；
- 修复轮次/停止条件可验证；
- 测试结果来自实际命令执行；
- 用户已有修改保护有测试；
- 文档反映真实实现，未完成能力明确列出。

**不能声称：**

- 真实模型已经能自主完成该闭环；
- 自动修复能解决任意测试失败；
- 已实现 exactly-once、跨文件事务或 OS 沙箱。

当前改动未提交 Git；未 reset/stash/checkout，未修改 Codex 研究仓库。
