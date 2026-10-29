# DCA 交互式 TUI

## 启动

在仓库根目录：

```powershell
# 已安装的入口
.\.venv\Scripts\dca.exe tui --cwd . --model openai:deepseek-chat

# 或
.\.venv\Scripts\python.exe -m dca tui --cwd . --model openai:deepseek-chat

# uv（本机需要设置工作区缓存目录）
$env:UV_CACHE_DIR = "$PWD\.uv-cache"
uv run dca tui --cwd . --model openai:deepseek-chat
```

不传 `--cwd` 时，TUI 会恢复 `.dca/workspaces.json` 中保存的默认工作区；显式 `--cwd`
只影响本次启动，不会覆盖上次保存的选择。若 `--cwd` 与启动目录相同，仍会恢复保存值；
只有指向不同目录时才作为显式覆盖。

不传 `--model` 也能进入 TUI；先用 `/settings` 配置 profile，再用 `/model` 菜单选择。
真正执行仍需要对应 provider 的 API key 和有效连接。

## 界面

```text
┌ Header ─────────────────────────────────────────────┐
│ DCA · DeepAgents Coding Agent                       │
├ Chat / transcript ──────────────────────────────────┤
│ > 修复 calc.py 的加法 bug                            │
│ [status] analyzing task and repository              │
│ [tool] edit_file started                            │
│ [approval] ...                                      │
│ Agent ...                                           │
├ Status bar ─────────────────────────────────────────┤
│ workspace | session | model | state | permission    │
├ Composer ───────────────────────────────────────────┤
│ 输入任务...                                          │
└ Footer ─────────────────────────────────────────────┘
```

状态来自真实事件：

- `planning` / `planned`
- `modifying`
- `reviewing`
- `verifying`
- `repairing`
- `waiting_approval`
- `completed` / `failed` / `cancelled` / `error`

不是计时器伪造的进度。

## 键盘

| 键 | 行为 |
|---|---|
| `Enter` | 提交输入 |
| `Shift+Enter` / `Ctrl+J` | 在输入框换行 |
| `Ctrl+C`（执行中） | 向真实 Session 发送取消请求；不直接退出 |
| `Ctrl+C`（空闲） | 提示退出方式，不退出 |
| `Ctrl+Q` / `/quit` | 空闲时退出；执行中拒绝并提示先取消 |
| `Ctrl+L` | 清空显示（不删除持久化 Session） |

## 斜杠命令

| 命令 | 实际行为 |
|---|---|
| `/help` | 显示命令帮助 |
| `/status` | 当前工作区、Session、Turn、模型、状态、权限 |
| `/clear` | 只清空聊天显示；不删除 `.dca` 持久化 |
| `/model` | 打开键盘模型选择菜单；Enter 切换，Esc 取消 |
| `/model list` | 列出 profile、provider:model、key 是否配置 |
| `/model test` | 对当前 profile 发起真实连接测试 |
| `/model <profile>` | 切换到持久化 profile，创建真实模型实例 |
| `/model <provider:model>` | 选择唯一匹配的持久化 profile |
| `/workspace` | 打开工作区菜单：当前/最近、路径、目录浏览器、校验、新建、切换 |
| `/workspace <绝对路径>` | 直接校验并切换工作区；不存在时不会自动创建 |
| `/allow <path>` | 明确增加一个允许写入的文件；用于新建文件或用户确认的目标 |
| `/review` | 对最后一次真实 Diff 调用 `DiffReviewer` |
| `/diff` | 打开实际 workspace Diff 查看器 |
| `/permissions` | 显示真实 policy/read-only/审批设置，不能扩大权限 |
| `/cancel` | 取消当前真实 Turn |
| `/quit` | 安全退出 |

## 审批

审批通过 Textual modal 显示：

- tool
- risk
- path
- argv
- cwd
- details

选择：

- `Allow`：仅本次
- `Always`：当前 Session 同工具 + 同 args_hash
- `Deny`：拒绝，实际工具不会执行

审批不是 OS 沙箱；已批准的命令仍可能访问工作区外资源。

## Diff

`workspace.diff` 事件包含真实 Diff。TUI 在聊天区显示路径/行数摘要，`/diff`
在只读 `TextArea` 中显示完整 Diff。

## 流式边界（重要）

当前 DCA 执行内核：

- **工具/会话/审批/工作流状态**是实时事件，TUI 边执行边刷新；
- TUI 传入 `assistant_delta` 回调时，`AgentAdapter` 使用 LangGraph 的
  `stream_mode=["messages","values"]`；provider 真正产生 `AIMessageChunk` 时，
  TUI 增量显示文本；
- 增量累积在单独的 `StreamView` 中整体重绘，结束时一次性写入最终 Markdown；
  不把每个 provider chunk 直接写成 RichLog 的独立行（否则中文会一个字一行）；
- 非流式 provider/测试替身只产生完整 `AIMessage`，此时最终 Agent 文本在
  `session.completed.final_message` 到达时显示。

因此 token 流式路径已实现，但**真实 provider 的 token 增量尚未在本环境验证**。
不把最终一次性消息称为 token streaming。

## 测试

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/test_tui.py tests/unit/test_tui_events.py -q
```

测试使用 Textual `run_test()` headless Pilot、真实临时工作区、真实 `edit_file`、
真实 pytest 和 ScriptedModel；不启动真实模型 provider。

## 未验证

- 真实 Windows Terminal/PowerShell 的视觉布局与鼠标交互；
- 真实模型 token 流（内核尚无）；
- 真实 provider 网络失败、长时任务、实际鼠标审批；
- TUI 关闭时对后台线程的硬保证；`/quit` 会拒绝在 busy 时退出，但终端被强制关闭
  不在应用控制范围内。
