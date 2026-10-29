# Task 014 验收报告 · 可选、可持久化的 TUI 工作区

- 日期：2026-10-29
- 仓库：`E:\deepagents-coding-agent`
- Python：3.12.13
- DeepAgents：0.7.32
- Textual：8.2.8
- 结论：**工作区选择/切换/持久化、运行时 WorkspaceService/SessionService 切换、
  Agent 实际写入新根、Shell cwd、基本 TUI 菜单已实现并通过测试；
  OS 级 Shell 隔离、完整 UI 历史 Session 恢复、真实 UNC/ACL 场景未验证**

---

## 1. 调查到的真实结构

| 项 | 真实路径/事实 |
|---|---|
| TUI 入口 | `src/dca/cli/main.py::_cmd_tui` → `DcaTuiApp` |
| 控制器 | `src/dca/tui/controller.py::TuiController` |
| 工作区 | `src/dca/services/workspace.py::WorkspaceService` |
| 工具上下文 | `src/dca/tools/registry.py::ToolContext`；每次 Session 用当前 `workspace` 构造 |
| Agent | `TaskSessionManager.run(SessionConfig(workspace_root=...))` → `AgentAdapter` |
| DeepAgents 绑定 | `src/dca/agent/adapter.py::AgentAdapter._build` → `create_deep_agent(model=...)` |
| Codebase | `CodebaseService(ctx.workspace)` / `TaskPlanner` |
| Diff/变更 | `ChangeSetManager(self.workspace, ...)`；`git status` cwd 是 `workspace.root` |
| 执行 | `ExecutionService(root)`；`run_command` 的 cwd 先 `workspace.resolve` |
| Session | `SessionStore.sessions.workspace_root / real_workspace_root`；`SessionService.load_session` 使用记录值 |
| 测试 | pytest + pytest-asyncio + Textual Pilot |

当前项目没有使用 DeepAgents `FilesystemBackend`/`CompositeBackend`/`StateBackend`；
文件工具是项目自己的 `WorkspaceService` + `ToolContext`。因此本次没有引入第二个 Backend，
而是把现有 `WorkspaceService` 作为唯一文件边界。

---

## 2. 实现

### 2.1 新增

- `src/dca/workspace_state.py`
  - `WorkspaceConfig`
  - `WorkspaceConfigStore`（原子写入、损坏显式错误）
  - `WorkspaceCandidate`
  - `WorkspaceManager`（校验、探针、切换、最近列表、镜像）
  - `default_workspace_state_path`
- `src/dca/tui/workspace_menu.py`
  - `WorkspaceScreen`：当前/最近、路径输入、Validate、Switch、New folder、Cancel
  - `DirectoryBrowserScreen`：键盘目录浏览，支持中文/空格路径
- `tests/unit/test_workspace_state.py`

### 2.2 修改

- `src/dca/tui/controller.py`
  - `TuiController.workspace_manager`
  - `workspace_entries()`
  - `validate_workspace()`
  - `switch_workspace(path, create=False)`
    - busy 拒绝
    - 校验候选
    - 创建新的 `SessionService`
    - 持久化配置
    - 替换 `self.workspace` / `self.lifecycle`
    - 清空旧的 allowed_files、last_report、Diff
    - 把 workspace-local model config 复制到新根（若目标不存在）
- `src/dca/tui/app.py`
  - `/workspace`、`/cwd`
  - `WorkspaceScreen` / `DirectoryBrowserScreen`
  - 状态栏刷新与工作区错误提示
- `src/dca/cli/main.py`
  - 启动时读取最近默认工作区（无显式 `--cwd` 时）
  - 保存当前工作区
  - 保存失败/上次工作区失效时显示提示，不静默改到其他目录
- `docs/WORKSPACE.md`
- `docs/TUI.md`、`README.md`、`ARCHITECTURE.md`、`DEVELOPMENT.md`、
  `AGENTS.md`、`TESTING.md`、`SECURITY.md`

---

## 3. 工作区校验

`WorkspaceManager.validate_candidate`：

1. 必须绝对路径；
2. 不存在时只有 `create=True`（TUI New folder）才创建；
3. `Path.resolve(strict=True)`；
4. 必须是目录；
5. 使用 `WorkspaceService` 再检查根；
6. 实际创建 `.dca-workspace-probe-<uuid>.tmp`，写入、读取、删除；
7. 失败返回 `workspace_not_found` / `workspace_create_failed` /
   `workspace_unavailable` / `workspace_not_writable`；
8. 不静默回退。

探针是应用层可写性检查，不是 ACL 的永久保证；后续工具仍走 `WorkspaceService.resolve`
和 PermissionService。

---

## 4. 切换后的真实绑定

切换顺序：

```text
WorkspaceScreen / /workspace
  -> TuiController.switch_workspace
  -> WorkspaceManager.validate_candidate
  -> SessionService(new_root)
  -> WorkspaceManager.switch (atomic state save)
  -> self.workspace = new WorkspaceService
  -> self.lifecycle = new SessionService
```

下一次任务：

```text
TuiController.run_task
  -> SessionConfig(workspace_root=self.workspace.root, lifecycle=self.lifecycle)
  -> CodeChangeWorkflow(self.workspace, ...)
  -> TaskPlanner(self.workspace)
  -> ChangeSetManager(self.workspace)
  -> SessionAgentRunner
  -> TaskSessionManager.run
  -> ToolContext(workspace=self.workspace, execution=ExecutionService(new_root))
  -> AgentAdapter -> create_deep_agent
```

因此文件读写、代码库检索、Diff、验证命令、`run_command` 的 cwd 和 Agent 工具
都使用新根。测试 `test_agent_write_after_switch_uses_new_workspace` 实际通过
`edit_file` 在 B 创建文件，并断言 A 没有该文件。

---

## 5. 持久化与 Session

工作区状态：

```text
<workspace>\.dca\workspaces.json
```

```json
{
  "version": 1,
  "default_workspace": "E:\\Projects\\Demo",
  "recent": ["E:\\Projects\\Demo", "E:\\Projects\\Other"]
}
```

- 原子写；失败时切换不生效；
- 成功后镜像到新工作区 `.dca/workspaces.json`；
- CLI 无 `--cwd` 时读取记录默认值；失效时提示重新选择，不静默改到别处；
- 配置损坏显式报错，不覆盖。

Session：

- `SessionStore` 已保存 `workspace_root` / `real_workspace_root`；
- `SessionService.load_session` 使用 Session 记录值；
- 旧 Session 文件留在旧工作区，不移动/删除；
- TUI 当前没有历史 Session 列表/恢复 UI；CLI `dca resume` 使用记录的工作区。

---

## 6. Shell 边界

- `run_command` 的 cwd 经 `WorkspaceService.resolve`，`ExecutionService.run` 再检查根；
- `ExecutionService` 是进程生命周期服务，不是 OS 沙箱；
- 已批准子进程仍可能访问工作区外文件；
- 没有可用的 OS 隔离后端时 `requires_isolation` fail-closed；
- 不声称 `WorkspaceService` 或 DeepAgents backend 提供了完整 OS 隔离。

实际测试：

```text
ExecutionService(new_root).run(
    CommandSpec(argv=(python, "-c", "Path('cwd.txt').write_text('ok')"), cwd=new_root)
)
```

确认文件生成在新根。

---

## 7. 测试结果

```text
.\.venv\Scripts\python.exe -m pytest -q
277 passed, 0 skipped, exit 0
```

```text
coverage total: 84
ruff format/check: exit 0
mypy: 0 issues in 65 source files
```

关键测试：

- `test_switch_valid_directory_and_persist_recent`
  - 中文/空格路径；最近列表；配置与镜像；
- `test_missing_directory_rejected_and_create_is_explicit`
- `test_switch_cancel_and_busy_do_not_change_workspace`
- `test_switch_save_failure_keeps_old_workspace`
- `test_workspace_config_corruption_is_explicit`
- `test_workspace_probe_checks_write_permission`（模拟写拒绝）
- `test_agent_write_after_switch_uses_new_workspace`（真实 edit_file；报告 Diff 路径；
  真实 `CodebaseService.search_code` 命中新根文件）
- `test_empty_project_infers_binary_search_file`
- `test_empty_project_agent_creates_inferred_file`（真实 edit_file）
- `test_empty_project_does_not_infer_when_user_says_no_file`
- `test_empty_project_does_not_infer_for_read_only_question`
- `test_read_write_after_switch_uses_new_root`
- `test_shell_cwd_is_new_workspace`（真实子进程）
- `test_session_service_restores_recorded_workspace`
- `test_tui_workspace_menu_cancel_and_switch`
- 既有 `test_workspace.py` 路径穿越、symlink/junction 越界测试。

---

## 8. 未验证/限制

| 项 | 状态 |
|---|---|
| 实际 Windows ACL 拒绝写测试 | 仅用模拟 `Path.write_text` 拒绝；未创建真实 deny ACE |
| UNC 路径实际网络共享 | 未验证 |
| 真实失效网络盘 | 未验证 |
| TUI 目录浏览器全部键盘路径 | 只测打开/取消；未逐步覆盖所有目录项 |
| TUI 历史 Session 列表/恢复 UI | **未实现**；CLI resume 使用记录工作区 |
| OS 级 Shell 隔离 | **未实现**；已批准命令可访问根外 |
| DeepAgents FilesystemBackend | 当前项目未使用；没有“切换 Backend”实现 |
| 真实 Windows Terminal 视觉/鼠标 | headless Textual |
| 切换时旧 Session 未完成任务 | 没有迁移/自动恢复；旧 Session 保留原工作区 |

---

## 9. 手动验收 A/B

在隔离临时目录创建：

```text
Project A 中文/a.txt       PROJECT_A
Project A 中文/src/demo.py
Project B with spaces/b.txt PROJECT_B
Project B with spaces/src/demo.py
```

1. 启动 `dca tui --cwd "<Project A>"`；
2. `/workspace` 查看当前，Esc 取消，确认无变化；
3. `/workspace` 输入 B，Validate，Switch；
4. 让 Agent 读取/修改 `b.txt`，确认 A 不变、B 变化；
5. 重启（不带 `--cwd`，从启动根或 B），确认默认回到 B；
6. 用 `dca resume <old-turn>` 恢复旧 Session，确认使用旧 Session 的 A；
7. 用路径穿越/链接访问 A 外文件，确认 Permission/Workspace 拒绝；
8. 用已审批的 `run_command` 确认 cwd 为 B；同时记录它仍然不是 OS 沙箱。

---

## 10. 风险与建议

1. **Shell 隔离缺口最大**：工作区选择不能替代 OS sandbox；高风险命令仍需禁用/审批。
2. **权限探针是瞬时检查**：ACL/网络盘可在之后变化；工具执行时仍必须重新校验。
3. **工作区配置是 workspace-local**：通过镜像支持从新根重启；若用户删除 `.dca`，
   最近列表丢失，但项目文件不受影响。
4. **模型配置复制**：切换时仅当新根没有 model-config 才复制；新根已有配置时保留新根。
5. **网络盘/移动盘**：恢复前需要重新选择。
6. **历史 Session**：没有 TUI 恢复 UI；已存在 CLI 路径，后续应补 TUI 列表。

---

## 11. 实际命令

```text
.\.venv\Scripts\python.exe -m pytest -q
277 passed, 0 skipped, exit 0

.\.venv\Scripts\python.exe -m coverage run --source=src/dca -m pytest -q
277 passed, exit 0
coverage total: 84

ruff format/check: exit 0
mypy: 0 issues in 65 source files
```

未执行 Git commit/reset/stash/checkout。
