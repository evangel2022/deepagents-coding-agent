# SPEC · 代码修改与验证工作流

- 状态：**已实现 v0.1（离线可测；真实模型端到端未验证）**
- 版本：1.0
- 适用：CLI `change`、Session 编排层、Tool Layer 写入守卫、测试/验收
- 关联：`ARCHITECTURE.md`、`SECURITY.md`、`specs/workspace-and-tools.md`、
  `docs/CODE_CHANGE_WORKFLOW.md`

---

## 1. 边界与设计选择

本工作流是 **Session 之上的应用编排层**，不新建第二套 LangGraph 状态机。

```text
CLI change
  -> CodeChangeWorkflow
       -> TaskPlanner / EvidenceCollector   (只读)
       -> ChangeSetManager                 (基线、范围、脏文件)
       -> SessionAgentRunner -> TaskSessionManager -> AgentAdapter
       -> DiffReviewer                     (独立、以实际 Diff 为输入)
       -> VerificationRunner               (真实命令执行)
       -> RepairController                 (最多 3 次修复)
       -> ExecutionReport
```

`CodeChangeWorkflow` 只调用现有 Session/Agent 路径；工具仍是唯一能产生副作用的地方。
CLI `change` 的每次实际 Agent 尝试经 `TaskSessionManager` 创建 Session/Turn；修复尝试
是独立 Turn。写入范围通过 `ToolContext.write_scope` 在 `edit_file` 执行前检查，默认
`None` 时保持旧行为。

状态：`planning` → `planned` → `modifying` → `reviewing` → `verifying` →
（失败且有修复预算时）`repairing` → `completed` / `failed` / `cancelled` /
`waiting_approval` / `error`。CLI 将这些阶段写到 stderr；最终 JSON 的
`status` 为 `passed|failed|needs_approval|cancelled|error`。

## 2. 阶段 A：任务计划

`TaskPlanner.plan(task, allowed_files=..., ...)` 输出 `TaskPlan`：

| 字段 | 内容 |
|---|---|
| `goal` | 原始任务/目标 |
| `constraints` | 只读规划、工作区限制、禁止覆盖用户修改、禁止 stash/reset 等 |
| `changes` | `PlannedChange(path, reason, requirement, risk, tests, evidence)` |
| `evidence` | 带 path/line/snippet 的 `EvidenceRef` |
| `verification_commands` | 项目发现或显式提供的命令名 |
| `approvals_required` | 高风险所需人工确认 |
| `risks` | 风险列表 |
| `read_only_phase=True` | 规划阶段不写文件 |
| `created_at` | UTC 时间 |

规划默认只调用 `CodebaseService.context`/索引和只读文件读取；测试通过前后文件
哈希验证没有写入。

## 3. 阶段 B/C：证据、基线与范围

`ChangeSetManager(workspace, allowed_files, protect_dirty=True)`：

- 记录 `git status --porcelain=v1 --untracked-files=all`；
- 对工作区文件做有界 SHA-256 基线；
- 记录 dirty paths；
- `assert_write_allowed(path)`：
  - 必须属于 `allowed_files`，否则 `ChangeScopeError`；
  - 受保护路径拒绝；
  - 目标在基线 Git 中有未提交修改时 `DirtyWorkspaceError`；
- 不执行 stash/checkout/reset/clean；
- 基线/收集均不跟随 symlink/junction，不进入 `.git/.dca/.venv/...`；
- 扫描超过 5000 文件标记 `scan_truncated`，不能声称完整范围。

**已知竞态**：如果在基线后、写入前有另一个进程修改目标，当前实现不能检测这个
时间窗口；它只在工作流开始和收集时比较。没有 OS 级文件锁。

## 4. 阶段 D/E：受控修改与 Diff 审查

`edit_file` 在 Permission 之前检查 `ToolContext.write_scope`；越界/脏目标返回
结构化 denied，不写文件。工作流收集实际 before/after，生成 unified diff。

`DiffReviewer` 独立于生成过程，输入 `ChangeSet + TaskPlan`，规则：

| 规则 | 严重度 | 阻断 |
|---|---|---|
| 未计划修改 (`unplanned_change`) | HIGH | 是 |
| 范围外变更 (`outside_change_scope`) | CRITICAL | 是 |
| 删除文件 (`deleted_file`) | HIGH | 是 |
| 秘密/凭据 (`possible_secret`) | CRITICAL | 是 |
| `shell=True` / `eval/exec` / `os.system` | HIGH/CRITICAL | 是 |
| 调试输出/断点 | LOW | 否 |
| 源码变更但无测试变更 | MEDIUM | 否（需报告/判断） |
| 单文件 >400 行 | MEDIUM | 否 |
| 脏目标被修改 | HIGH | 是 |

行号来自实际 unified diff 的新文件 hunk；不是模型自述。

## 5. 阶段 F：验证

`discover_verification_commands` 只自动发现 **Python + tests + pyproject/setup** 的
`python -m pytest -q`。其他生态必须显式传入 `--verify-command`，不猜测
`npm test`/构建命令。

`VerificationRunner`：

- 显式 argv，`shell=False`；
- 在授权工作区 cwd；
- 使用现有 `ExecutionService` 的超时/取消/输出上限；
- 记录 name、argv、status、exit code、stdout/stderr 摘要、真实 `duration_ms`；
- 状态：`passed` / `failed` / `not_run` / `skipped`；
- 未批准/未允许/空 argv/非法超时 → `not_run`，绝不会记为通过；
- 不把模型文字当验证结果。

## 6. 阶段 G：有限修复

`RepairController(max_attempts<=3)`：

- 只有真实 `VerificationResult` 失败才进入；
- 每轮调用修复回调，重新执行验证；
- 修复回调无文件变化 → `no_changes` 停止；
- 相同失败签名连续出现 → `no_progress` 停止；
- 修复异常 → `repair_error` 停止；
- 最多 3 次修复尝试（不是 3 次模型调用）；
- 改变权限、删除数据、不可逆操作、扩大安全边界：工作流不自动做，停给人工；
- 不承诺 exactly-once；外部命令可能重复产生副作用，报告中保留失败/重试事实。

## 7. 阶段 H：报告

`ExecutionReport` 包含：

1. `plan`：需求、约束、文件、风险、验证计划、审批；
2. `changes`：实际文件、before/after sha、Diff、allowed/planned；
3. `review`：findings、严重度、真实 path/line、blocking；
4. `verification`：每条命令的真实状态/exit/耗时/输出摘要；
5. `repair_run`：每轮错误、修改文件、结果、停止原因；
6. `unexecuted`：未执行/未验证项；
7. `risks`/`approvals`/`notes`；
8. `status`/`passed` 和证据。

`passed=True` 必须同时满足：

- Agent 状态 completed；
- `ChangeSet.scope_ok`；
- 没有阻断 Review；
- 至少有一个真实文件变更；
- 至少一条验证命令；
- 所有 required 命令真实 `passed`；
- `unexecuted` 为空。

没有验证命令、没有变更、agent 失败、验证未执行、范围异常都只能是 failed。

## 8. 人工审批边界

工作流本身不替代 Tool Permission/Approval：

- 高风险计划：`WorkflowOptions.human_approved=False` 时在 Agent 前停止；
- 已有用户修改的目标：在 Agent 前停止，要求人工合并；
- 工具级 ASK 仍由现有 `PermissionService`/`ApprovalHandler` 处理；
- 删除/权限策略/安全边界/不可逆操作不发自动修复；
- `--human-approved` 是显式人工确认标记，不是自动审批所有工具调用。

## 9. 已知限制

- 计划由确定性 Context Builder + 规则生成，不是 LLM 自主规划；真实模型规划未验证；
- 没有 Tree-sitter/AST，符号证据是文本；
- 没有跨文件事务；多文件修改中途失败不会自动回滚；
- 没有 OS 沙箱；验证命令可以访问工作区外（继承现有安全边界）；
- 没有 exactly-once，重试可能重复外部副作用；
- 脏文件检测依赖 Git；未提交/未跟踪目标会被保守阻断；
- 基线后外部并发写入的竞态未解决；
- 报告包含 Diff，可能很大；
- 真实模型 key 不可用，自动测试使用 ScriptedModel 和真实子进程/文件系统。

## 10. 测试与验收

新增测试文件：

- `tests/unit/test_workflow.py`：计划只读、范围/越界/symlink、脏文件、Diff 审查、
  真实验证失败/超时、修复上限/无进展、高风险审批、未执行不通过、失败 agent、
  真实 Git 脏文件。
- `tests/e2e/test_cli.py::test_cli_change_runs_plan_diff_verification_loop`：CLI 闭环。

完整测试与结果写入 `TESTING.md`；实际执行结果不能由本文档代替。
