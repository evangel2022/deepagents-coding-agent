# 工作区选择与切换

## 用途

TUI 可以把 Agent 的工作区切换到任意已授权的本地目录。切换后，文件工具、代码库检索、
Diff、验证命令和 Agent 的 `ToolContext` 都使用新的工作区；不是只改状态栏文本。

## TUI 操作

```text
/workspace          打开工作区菜单
/workspace <绝对路径>
                    直接校验并切换（不会自动新建）
```

菜单包含：

- Current：当前工作区；
- Path：绝对路径输入框；
- Browse…：键盘目录浏览器；
- Validate：实际检查目录/读取/写入权限；
- Switch：切换；
- New folder：显式创建目录并切换；
- Cancel / Esc：取消，不修改当前工作区；
- Recent workspaces：最近使用列表。

目录浏览器用方向键/Enter 进入目录，Esc 取消。

## 校验语义

`src/dca/workspace_state.py::WorkspaceManager.validate_candidate`：

1. 必须是绝对路径；
2. 不存在时必须显式 `create=True`（TUI 的 New folder）；
3. 规范化并 `Path.resolve(strict=True)`；
4. 必须存在且是目录；
5. 在目录中实际创建、写入、读取并删除临时探针文件；失败即拒绝；
6. 使用 `WorkspaceService` 再次验证工作区边界；
7. 解析符号链接/junction 后的真实路径作为工作区根；
8. 不静默回退到启动目录。

权限检查和探针是应用层检查，不是 OS 沙箱。目录可能在检查后被 ACL/网络状态改变，
后续工具仍会重新走 `WorkspaceService.resolve` 和 Permission。

### DSH / 受限沙箱

当前 DSH `workspace-write` 会话只允许写其 session workspace（本仓库为
`E:\deepagents-coding-agent`）。如果选择一个**已存在但位于该根之外**的目录，
探针会得到 `Permission denied`，代码会显示：

```text
workspace_not_writable: ... 当前进程可能运行在受限沙箱 ...
```

这不是路径语法错误，也不能通过放宽 `WorkspaceService` 解决。处理方式：

- 选择 `E:\deepagents-coding-agent` 下的子目录；或
- 退出 DSH 受限会话/切换到完整权限，在普通 Windows PowerShell 中运行 TUI；或
- 使用 DSH 提供的完整访问模式（若当前配置允许）。

不要为了绕过该拒绝而把工作区强制设为不可写目录；这会破坏文件写入的 fail-closed 语义。

## 持久化

默认：

```text
<workspace>\.dca\workspaces.json
```

内容：

```json
{
  "version": 1,
  "default_workspace": "E:\\Projects\\Demo",
  "recent": ["E:\\Projects\\Demo", "E:\\Projects\\Other"]
}
```

切换成功后：

- 原子写入原启动工作区的状态文件；
- 并镜像到新工作区的 `.dca/workspaces.json`，使从新目录重启也能恢复；
- 旧工作区文件不会被移动、删除或清理；
- 配置损坏时显示错误，不自动覆盖；需要用户修复/删除该状态文件后重新选择；
- 工作区配置保存失败时不切换当前工作区；
- 启动时**不会**用当前目录覆盖已保存的默认工作区。显式 `--cwd` 只影响本次启动，
  不重写上次选择；要恢复保存值，启动时不要传 `--cwd`。
  为了兼容常见的 `dca tui --cwd <launch-root>` 启动方式，若 `--cwd` 与启动目录相同，
  仍会恢复保存的工作区；只有当 `--cwd` 指向不同的目录时才作为显式覆盖。

模型配置 `<workspace>/.dca/model-config.json` 在切换时复制到新工作区（仅当目标不存在）。
它没有 API Key；API Key 仍在 Windows Credential Manager。

## Session

- 每个 Session 的 SQLite 行保存 `workspace_root` 和 `real_workspace_root`；
- `SessionService.load_session()` 使用 Session 记录的根，而不是全局最近目录；
- 旧 Session 留在旧工作区的 `.dca/state.db` 和 `.dca/sessions/`；
- TUI 切换工作区会创建新的 `SessionService`；不会移动或删除旧 Session；
- TUI 当前没有“历史 Session 列表/一键恢复”UI；已有 CLI `dca resume` 使用记录的
  `workspace_root`。这是已知交互缺口，不是数据丢失。

## Shell 与隔离边界

- `run_command` 的 `cwd` 先经 `WorkspaceService.resolve`，`ExecutionService` 再检查
  cwd 在根内；测试实际执行了子进程并确认 cwd；
- `ExecutionService` 不是 OS 沙箱。已批准的子进程仍可能访问工作区外文件；
- 当前没有可用的 OS 隔离后端，`requires_isolation=true` fail-closed；
- 不能把 `WorkspaceService` 或 DeepAgents `virtual_mode` 宣称为完整操作系统沙箱；
- 需要隔离的命令仍应按现有安全策略审批/禁用。

## Windows 注意事项

- 支持盘符绝对路径、反斜杠、中文、空格；
- UNC 路径由 `Path`/`Path.resolve` 处理；失效网络盘会在存在性/探针检查处报错；
- junction/symlink 根会被解析为真实路径；工作区内部的链接越界仍由
  `WorkspaceService.resolve` 拒绝；
- 无写权限或网络盘断开时，探针检查失败，旧工作区保留；
- 长期把工作区指向移动盘/网络盘时，恢复前需要重新确认它可用。

## 测试

```text
tests/unit/test_workspace_state.py
tests/unit/test_tui.py::test_tui_workspace_menu_cancel_and_switch
```

覆盖有效切换、中文/空格路径、目录不存在、显式新建、配置持久化、旧工作区保留、
busy 保护、写权限探针、Agent 实际写入新工作区、ExecutionService cwd、Session 记录根。
