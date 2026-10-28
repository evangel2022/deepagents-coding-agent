# 代码修改与验证工作流

DCA 的 `change` 命令提供一条可审查的最小闭环：

```text
任务计划（只读）
  -> 证据/上下文
  -> 修改前 Git/文件基线
  -> 受控 Agent 修改
  -> 实际 Diff 审查
  -> 真实命令验证
  -> 最多 3 次修复
  -> 结构化报告
```

它是现有 Session/Agent 之上的编排层，**不是**另一套 LangGraph 状态机。

## 使用方法

```powershell
dca change "给 parse_user 增加输入校验，并补测试" `
  --cwd E:\path\to\project `
  --model <provider:model> `
  --allow-file src\util.py `
  --allow-file tests\test_util.py `
  --verify-command "python -m pytest tests/test_util.py -q"
```

参数：

| 参数 | 说明 |
|---|---|
| `--allow-file` | 本轮允许修改的文件；不传时由 Context Builder 规划 |
| `--verify-command` | 显式验证命令（可重复）；不传时只发现 Python pytest 命令 |
| `--max-repairs` | 0..3，最多自动修复尝试轮数 |
| `--human-approved` | 明确确认高风险计划；没有它时高风险计划在 Agent 前停止 |
| `--non-interactive` | 工具审批全部拒绝（fail closed） |
| `--cwd` / `--model` | 工作区与模型 |

CLI 输出 `ExecutionReport` JSON，包含计划、实际 Diff、审查、验证、修复和失败项。
每次实际 Agent 尝试通过现有 `TaskSessionManager` 创建 Session/Turn；每个修复尝试是
独立 Turn，审计仍在 `.dca` 下。
CLI 的 stderr 会显示 `planning/planned/modifying/reviewing/verifying/repairing/
completed|failed|cancelled|waiting_approval` 阶段；`--quiet` 关闭阶段输出，但保留最终 JSON。

## 安全边界

- 只能修改 `--allow-file`/计划中列出的文件；
- 修改前记录 Git status 和有界文件哈希；
- 目标已有未提交修改时 **不覆盖**，不自动 stash/checkout/reset/clean；
- 工作区之外的路径和 symlink/junction 逃逸由 `WorkspaceService` 拒绝；
- `.env`、密钥、凭据、证书等受保护路径由现有策略拒绝；
- 工具审批仍走现有 `PermissionService`；
- 验证命令是显式 argv，不使用 shell；
- 高风险/删除/不可逆/扩大安全边界必须人工确认，工作流不会自动修复这些。

## 为什么不能直接相信“测试通过”

`ExecutionReport.passed` 只在以下条件全部成立时为 true：

1. Agent 正常 completed；
2. 所有变更都在计划范围；
3. Diff 审查无阻断 finding；
4. 至少有一个真实文件变更；
5. 至少执行了一条验证命令；
6. 所有 required 命令的真实退出码为 0；
7. `unexecuted` 为空。

模型文字、计划文字、审查文字都不能替代第 4-7 条。

## 真实执行与限制

- 验证使用现有 `ExecutionService`：真实子进程、真实 exit code、真实耗时；超时/取消会记录；
- 自动修复最多 3 次，错误重复且无进展时停止；
- 没有真实模型 key 时，测试使用 ScriptedModel + 真实文件/子进程；真实模型端到端尚未验证；
- 没有自动 commit、stash、reset；
- 没有跨文件事务/回滚；外部副作用重试不保证 exactly-once；
- 计划是确定性 Context Builder + 规则，不是经过验证的 LLM 规划；
- 没有 AST/Tree-sitter；符号/证据是文本匹配；
- Git 脏文件检测只覆盖 Git 可见状态；基线后的外部并发写入存在竞态。

## 验证与证据

规格：[`specs/code-change-workflow.md`](../specs/code-change-workflow.md)

测试：

```powershell
python -m pytest tests/unit/test_workflow.py -q
python -m pytest tests/e2e/test_cli.py::test_cli_change_runs_plan_diff_verification_loop -q
```

完整测试结果记录在 `TESTING.md` 和最终任务报告；本文件不把未执行测试写成通过。
