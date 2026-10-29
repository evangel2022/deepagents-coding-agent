# 任务 011 验收报告 · Codex 风格 Textual TUI

- 日期：2026-10-28
- 仓库：`E:\deepagents-coding-agent`
- 环境：Windows、Python 3.12.13、DeepAgents 0.7.32、LangGraph 1.2.18
- TUI：Textual 8.2.8、Rich 15.0.0
- 模型：ScriptedModel 测试替身；真实 provider 未验证
- 结论：**TUI 核心交互、真实工作流、审批、取消、Diff 和测试刷新已通过；真实终端视觉与真实 provider token 流未验证**

---

## 1. 真实源码勘察

| 项 | 实际实现 |
|---|---|
| CLI 入口 | `src/dca/cli/main.py:main` / `[project.scripts] dca` |
| Agent 初始化 | `AgentAdapter._build` → `create_deep_agent` |
| 模型/工具执行 | `TaskSessionManager.run` → `AgentAdapter.run` → LangGraph |
| 工具装配 | `src/dca/tools/registry.py:build_tools` |
| 现有事件 | `EventBus` + `session.*` / `tool.*` / `approval.*` / `workspace.diff` |
| 审批 | `PermissionService` + `ApprovalHandler` |
| 取消 | `SessionService.request_cancel(turn_id)` + manager watcher |
| 池化/恢复 | SQLite Session/Turn/checkpoint（已有） |
| 旧 UI | `EventRenderer` 行式渲染 + `ConsoleApprovalHandler` |
| TUI 依赖 | `textual>=8.2.8`（`pyproject.toml`/`uv.lock`） |

DeepAgents 安装包本身只有 SDK，没有 `libs/code` TUI 源码；GitHub 的
`libs/code/deepagents_code/app.py` 表明其使用 Textual `App`、widgets、MessageStore、
StatusBar、Diff/Tool 消息和 Modal。本项目没有复制其远程 server/client 架构，而是用
更小的 `TuiController` 直接接现有 `CodeChangeWorkflow`。

---

## 2. 实现结构

```text
src/dca/tui/
  app.py          Textual App、ChatLog、Composer、StatusBar、DiffScreen
  controller.py   TuiController：复用 CodeChangeWorkflow，不复制执行逻辑
  events.py       EventBus/WorkflowProgress → TuiEvent 适配
  approval.py     TuiApprovalHandler + ApprovalScreen
```

线程模型：

```text
Textual UI thread
  └─ asyncio.to_thread(controller.run_task)
       └─ CodeChangeWorkflow → SessionAgentRunner → TaskSessionManager
            ├─ EventBus subscriber → call_from_thread → UI
            ├─ PermissionService → TuiApprovalHandler (blocking worker)
            │                      └─ ModalScreen on UI thread
            └─ SessionService.request_cancel (from Ctrl+C)
```

模型/工作流不在 UI 事件循环中阻塞；工具事件、审批事件、workflow 阶段通过
`call_from_thread` 回到界面。

---

## 3. 已实现

### 3.1 界面

- `Header` + 主聊天 `RichLog`；
- 多行 `TextArea` Composer；
- Enter 提交；Shift+Enter / Ctrl+J 换行；
- 真实状态栏：workspace、session、model、状态、L1 权限、快捷键；
- 长文本滚动（RichLog max 5000 行）；
- Agent 文本用 Rich Markdown 渲染；工具/错误/状态分行显示；
- `/diff` 只读 TextArea modal 显示真实 unified diff。

### 3.2 状态

`TuiEventSink` 只映射真实事件：

- `session.started`
- `tool.started/completed/failed/denied`
- `approval.requested/resolved`
- `workspace.diff`
- `test.finished`
- `session.completed/cancelled/failed`
- `WorkflowProgress` 的 `planning/planned/modifying/reviewing/verifying/repairing/...`

没有计时器伪造进度。

### 3.3 审批

- 真实 `ApprovalRequest` 显示 tool/risk/path/argv/cwd/details；
- Allow / Always / Deny；
- `Deny` 后真实 `edit_file` 不执行；
- 审批期间 worker 阻塞在 `PermissionService`，UI 保持响应；
- busy 时 Ctrl+C 会取消待审批并取消真实 Turn。

### 3.4 取消

- `TuiEventSink` 从 `session.started` 保存 `turn_id`；
- Ctrl+C / `/cancel` → `SessionService.request_cancel`；
- manager watcher 把取消传给 `CancelToken`；
- 实测 TUI cancel 最终 `WorkflowStatus.CANCELLED`，目标文件未被修改。

### 3.5 斜杠命令

`/help`、`/status`、`/clear`、`/model`、`/review`、`/diff`、`/permissions`、
`/cancel`、`/quit` 均有真实处理逻辑。

- `/review` 调用真实 `DiffReviewer`；
- `/diff` 读取真实 `workspace.diff` 事件；
- `/permissions` 读取实际 `Policy`/read-only；
- `/model` 只改变下一轮模型字符串，不验证 key；
- `/clear` 只清 UI，不删 Session；
- `/quit` 在 busy 时拒绝退出。

### 3.6 条件式流式

`SessionConfig.assistant_delta` 新增；`TuiController` 传入回调；
`AgentAdapter._stream_run` 使用：

```python
graph.stream(..., stream_mode=["messages", "values"])
```

仅当 provider 发出 `AIMessageChunk` 时增量显示。非流式 provider/测试替身使用
`session.completed.final_message`，不重复显示。

---

## 4. 实际测试

```text
uv run python -m pytest -q
250 passed, exit 0

uv run python -m coverage run --source=src/dca -m pytest -q
250 passed, exit 0
coverage total: 87

uv run ruff format --check src tests   -> exit 0
uv run ruff check src tests            -> exit 0
uv run mypy src                        -> 0 issues, 58 source files
```

TUI 测试：

- `tests/unit/test_tui.py`：21 个 Textual headless 测试；
- `tests/unit/test_tui_events.py`：3 个事件映射测试。

实际覆盖：

| 测试 | 结果 |
|---|---|
| TUI 启动/退出 | 通过 |
| `/help`、`/status` | 通过 |
| 真实工作流输入 → `edit_file` → `pytest` → 最终 `fixed` | 通过 |
| 审批 Modal 显示路径/工具 | 通过 |
| 审批拒绝不写文件 | 通过 |
| 真实取消到达 Session | 通过（最终 `cancelled`，文件未变） |
| 中文 + 多行输入 | 通过 |
| 长输出后 UI 仍响应 | 通过 |
| `/review` 真实 DiffReviewer | 通过 |
| `/diff` 真实 unified diff modal | 通过 |
| `/clear` 保留 session | 通过 |
| delta → final 不重复 | 通过 |
| 工具失败事件映射 | 通过 |

`test_tui_runs_real_workflow_with_scripted_model` 使用真实临时工作区、真实
`edit_file`、真实 pytest，不是只检查日志文本。

---

## 5. 启动命令

```powershell
.\.venv\Scripts\dca.exe tui --cwd . --model openai:deepseek-chat
```

也可不带 `--model` 启动，先 `/model provider:model`。真实执行需要 provider key。

`dca tui --help` 实际 exit 0。

---

## 6. 本次六项验收清单

| 清单 | 结果 | 证据/边界 |
|---|---|---|
| 界面可以启动；终端退出后恢复正常输入 | **部分通过** | `test_tui_starts_and_quits` 实际启动/退出 Textual App；源码 `App._shutdown` → `WindowsDriver.close()` → `_restore_console()`。当前代理无交互 TTY，未实际观察 Windows 控制台模式恢复 |
| 输入一句话，真实 Agent 能回复；不是硬编码 | **通过（测试模型）** | `test_tui_agent_reply_comes_from_model_graph` 用唯一 marker `MODEL-REPLY-6c1f0b`；经真实 DeepAgents/LangGraph/`TaskSessionManager` 返回并显示。真实 provider 未验证 |
| 长任务执行时看到真实状态变化 | **通过** | 真实工作流测试断言 `analyzing task`、`edit_file`、`diff`、`verification`、`completed`；事件来自 EventBus/WorkflowProgress |
| 工具调用失败显示真实错误 | **通过** | `test_tui_tool_failure_displays_real_error` 使用不存在文件，真实 `read_file` 失败并在 TUI 显示，非假成功 |
| 审批拒绝后危险操作没有执行 | **通过** | `test_tui_approval_denial_does_not_write` 点击 Deny，真实 `edit_file` 未执行，文件保持 `original` |
| 查看本轮真实代码 Diff | **通过** | 真实工作流修改 `calc.py`；`/diff` modal 断言包含 `return a + b` |

**未通过/未验证**：真实 Windows Terminal 的控制台模式恢复、真实模型回复、真实模型 token 流。

## 7. 未验证

- **真实 Windows Terminal/PowerShell 交互视觉**：当前环境执行代理没有交互 TTY；
  Textual 用 `App.run_test()` headless 在 Windows 上验证，未做真人终端截图/鼠标测试；
- **真实 provider token 流**：代码路径已实现，但没有 API key，未观察真实增量；
- **真实模型端到端 TUI**：未验证；
- **强制关闭终端后的资源保证**：`on_unmount` 会尝试取消，但进程被强制终止不在应用控制内；
- **鼠标交互/窗口 resize 视觉**：Textual 自身处理，未做实际终端矩阵测试；
- **真实审批交互**：headless 点击验证，未在真实 TTY 手工点击。

---

## 8. 已知限制

- TUI 仍是进程内同步工作流 + 后台线程，不是远程 agent server；
- `TuiController` 每个任务仍创建 CodeChangeWorkflow/Turn；多轮对话不是同一个 Agent checkpoint 的连续对话；
- `/model` 不验证 provider/key；
- 没有会话选择 UI、命令面板、完整帮助 modal、MCP；
- 审批与 planning 阶段的取消：planning 阶段没有 turn id 时 Ctrl+C 无法取消；
- 退出/关闭不能证明外部已启动子进程已全部终止；
- 没有 token 用量显示（不伪造）。

---

## 9. 判断

**TUI 最小可用验收：通过（离线/headless）。**

可以真实进行多轮输入，任务通过现有 Agent 内核执行，工具/状态实时显示，审批影响执行，
取消到达真实 Session，Diff/测试可查看，失败不伪装成功。

**不能声称：**

- 已在真实 Windows Terminal 人工操作验收；
- 真实模型 token 流已验证；
- 真实模型端到端 TUI 已通过；
- 已具备完整 Codex TUI 的命令面板、会话选择、远程 agent 协议。
