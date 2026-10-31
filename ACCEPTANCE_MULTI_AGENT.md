# 多 Agent 协作验收报告（受控最小实现）

- 日期：2026-10-29
- 仓库：`E:\deepagents-coding-agent`
- DeepAgents：0.7.32
- LangGraph：1.2.18
- LangChain：1.4.7
- Textual：8.2.8
- 结论：**任务模型、依赖调度、有界并行、只读 Research、受限 Coding、
  Test/Review 角色、超时/取消/有限重试、真实 Session 子 Agent、TUI `/team`/`/tasks`
  已实现并通过测试；没有启用 DeepAgents 原生 `task` 工具，没有真实模型团队 e2e，
  没有独立 worktree 并行写。**

---

## 1. 真实调查

| 项 | 事实 |
|---|---|
| TUI 入口 | `src/dca/cli/main.py::_cmd_tui` → `src/dca/tui/app.py::DcaTuiApp` |
| 主 Agent | `src/dca/agent/adapter.py::AgentAdapter` → `create_deep_agent(model=self._model, ...)` |
| Session | `src/dca/session/manager.py::TaskSessionManager.run` |
| 工具 | `src/dca/tools/registry.py::build_tools(ToolContext)` |
| 文件边界 | `src/dca/services/workspace.py::WorkspaceService` |
| 写范围 | `src/dca/workflow/changeset.py::ChangeSetManager` |
| Shell | `src/dca/services/execution.py::ExecutionService` |
| Session 持久化 | `SessionStore` 保存 Session/Turn/Approval/checkpoint |
| 事件 | `EventBus` + `TuiEventSink` |
| DeepAgents subagent | 已安装 `SubAgent`, `CompiledSubAgent`, `AsyncSubAgent`, `SubAgentMiddleware`; `create_deep_agent(subagents=...)` 存在 |
| 当前 AgentAdapter | 禁用 `GeneralPurposeSubagentProfile`；移除内置 filesystem middleware；只允许 DCA 六工具；不启用 `task` 工具 |

### 为什么没有直接启用 DeepAgents `task`

DeepAgents 0.7.32 确实提供 `SubAgent`/`task`，但当前 DCA `AgentAdapter` 的安全契约是：

- 只允许项目自己的六个工具；
- 禁用 DeepAgents general-purpose subagent；
- 工具节点必须与白名单一致，否则拒绝构建。

直接启用会绕过现有审批/写范围/事件/会话验证，且子 Agent 的并行与取消无法由现有
TUI 追踪。因此本次使用：

```text
MultiAgentCoordinator
  -> TaskScheduler
  -> SessionSubTaskExecutor
  -> 真实 TaskSessionManager / AgentAdapter
```

每个子 Agent 是独立真实 Session，而不是 DeepAgents `task` 工具；这是有意的安全选择，
不是“已复用原生 task”的声明。

---

## 2. 架构

```text
TUI /team <task>
  -> TuiController.run_team
  -> decompose_minimal
  -> TaskScheduler
       deps / max_concurrency / max_write_concurrency
       timeout / cancel / bounded retries
       -> SessionSubTaskExecutor (worker thread)
            -> TaskSessionManager
            -> ToolContext(allowed_tools=role tools)
            -> ChangeSetManager (Coding write_paths)
            -> AgentAdapter -> create_deep_agent
  -> MultiAgentCoordinator
       -> files_changed / tests_run / write path evidence
       -> accepted / conflicts / unverified
  -> TUI /tasks
```

角色工具：

| 角色 | 工具 | 写 |
|---|---|---|
| Research | read_file, search, codebase | 否 |
| Coding | read_file, search, codebase, edit_file | 仅 write_paths |
| Test | read_file, search, codebase, run_tests | 否 |
| Review | read_file, search, codebase | 否 |

`ToolContext.allowed_tools` 在 `build_tools()` 里过滤真实工具；Research 的模型即使
尝试 `edit_file`，工具节点也没有该工具，且 `read_only=True`。

---

## 3. 任务模型与调度

- `SubTask`: task_id、parent_task_id、title、objective、task_type、input_context、
  dependencies、assigned_agent、allowed_tools、workspace_id、read_paths、
  write_paths、status、attempt_count、timeout_s、estimated_budget、
  actual_usage、result、error、verification_evidence
- 状态：pending / ready / running / blocked / succeeded / failed / cancelled /
  needs_review
- 校验：
  - 唯一 task_id；
  - 依赖存在、无自依赖、无循环；
  - 共享 write path 的无依赖写任务 → `TaskConflictError`；
  - Research/Review/Test 不能声明 write_paths；
  - allowed_tools 必须是角色允许工具子集。
- 调度：
  - `ThreadPoolExecutor(max_concurrency)`；
  - 依赖全部 succeeded 才 ready；
  - 共享工作区写并发固定 1；
  - 失败依赖 → blocked；
  - timeout/cancel → CancelToken；底层线程/模型中断 best-effort；
  - retry 只针对 `retryable=True`，默认最多 1 次；
  - 鉴权失败/权限/参数错误不重试；
  - total timeout、max tasks、max total calls。

---

## 4. 结果验收

`MultiAgentCoordinator` 不把自然语言“完成”当成功：

- Coding succeeded 但 `files_changed` 为空 → 未验证；
- Test succeeded 但 `tests_run` 为空 → 未验证；
- write path 实际不存在 → 未验证；
- 团队仍有 failed/blocked → 不 accepted；
- `unverified` 和 `conflicts` 在 TUI `/tasks` 和最终报告显示。

---

## 5. TUI

```text
/allow <file>  为 Coding 指定写入范围
/team <task>   运行最小 Research -> Coding -> Test -> Review
/tasks         查看最近团队任务状态
```

TUI 状态来自真实 `SubTaskEvent`，没有模拟进度。

当前限制：TUI 没有单独“取消一个子任务/重试失败子任务”的按钮；Ctrl+C 取消整组。
`/tasks` 只展示最近一次团队运行，不持久化团队计划。

---

## 6. 测试

```text
.\.venv\Scripts\python.exe -m pytest -q
294 passed, 0 skipped, exit 0

coverage total: 84
ruff format/check: exit 0
mypy: 0 issues in 67 source files
```

多 Agent 测试：

- `tests/unit/test_multiagent.py`（10 个）：
  - 重复 ID、依赖环、共享写路径冲突；
  - 只读并行峰值不超过 max_concurrency；
  - 依赖顺序；
  - 失败阻断；
  - 可恢复错误有限重试、鉴权错误不重试；
  - timeout/cancel 状态；
  - 角色工具白名单；
  - 真实 Coding Session `edit_file` 产生实际变更；
  - Research 尝试修改真实文件被拒绝且文件不变；
  - Coordinator 不把未验证团队当 accepted。
- `tests/unit/test_tui.py::test_tui_team_command_tracks_real_subtask`：
  真实 `/team` Research 子任务 + `/tasks` 状态。

---

## 7. 未验证 / 未实现

| 项 | 状态 |
|---|---|
| 真实 DeepSeek/OpenAI 多 Agent 运行 | **未验证**；无外部 key |
| DeepAgents 原生 `task` 工具 | **未启用** |
| 独立 Git worktree / 并行写 | **未实现**；共享工作区写并发=1 |
| 子 Agent 独立模型配置 | 当前共用主模型；接口未做 per-role model |
| 单任务 TUI 取消/重试 | 未实现；只有整组 Ctrl+C |
| 精确 token/费用 | 不伪造；`actual_usage.available=False` |
| 模型调用真正中断 | 只能通过 CancelToken best-effort；底层线程可能短暂继续 |
| 多 Agent 持久化计划 | 未实现；只有 Session/Turn 持久化 |
| 真实 Windows 人工 TUI 视觉 | 未验证；headless |
| 冲突整合（自动 merge） | 未实现；冲突/重叠写任务预检并拒绝并行 |

---

## 8. 手工验收

```powershell
cd E:\deepagents-coding-agent
.\.venv\Scripts\dca.exe tui --cwd E:\deepagents-coding-agent
```

```text
/allow some_file.py
/team implement a small function in some_file.py
/tasks
```

Research 先运行；没有 write scope 时只运行 Research。
Coding 成功后 Test 需要 `.dca/policy.toml` 配置真实测试命令；没有测试证据时最终
`accepted=False`，不会虚报通过。

---

## 9. 修改文件

新增：

- `src/dca/multiagent/__init__.py`
- `src/dca/multiagent/models.py`
- `src/dca/multiagent/scheduler.py`
- `src/dca/multiagent/executor.py`
- `src/dca/multiagent/coordinator.py`
- `tests/unit/test_multiagent.py`
- `docs/MULTI_AGENT.md`
- `ACCEPTANCE_MULTI_AGENT.md`

修改：

- `src/dca/tools/registry.py`（`allowed_tools` 过滤）
- `src/dca/session/manager.py`（`allowed_tools`, external cancel token）
- `src/dca/tui/controller.py`（`/team`, `/tasks`, cancel)
- `src/dca/tui/app.py`（`/team`, `/tasks`)
- `tests/unit/test_tui.py`
- 文档/计数

未执行 Git commit/reset/stash/checkout。
