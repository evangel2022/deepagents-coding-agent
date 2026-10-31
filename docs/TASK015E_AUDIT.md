# Task 015-E 只读审计

- 日期：2026-10-31
- 仓库：`E:\deepagents-coding-agent`
- 分支：`main`
- HEAD：`dd9a6d3 12`
- Git：`git version 2.56.0.windows.3`
- `.git` 为目录（worktree list 仅有主工作树）
- 当前主工作树存在大量 Task 015-B/C/D 的未提交修改和未跟踪文件

## 已证实事实

### Git 状态

```text
git status --short --branch
## main...origin/main
 M ACCEPTANCE_MULTI_AGENT.md
 ...（Task 015-B/C/D 的已修改源码与文档）
?? ACCEPTANCE_TASK015B.md
?? src/dca/multiagent/registry.py
?? src/dca/multiagent/resources.py
?? src/dca/tui/task_monitor.py
...
```

`git worktree list --porcelain`：

```text
worktree E:/deepagents-coding-agent
HEAD dd9a6d3c4627d92121aea4d18e961d4b860414df
branch refs/heads/main
```

### 结论

HEAD `dd9a6d3` **不含**未提交的 Task 015-D Worktree 代码。  
因此：

- 不能把 HEAD 当作包含 015-D 的完整基线；
- 不能从当前 HEAD 创建实际任务 Worktree；
- 本任务只在**临时 Git 仓库**测试 WorktreeManager；
- 当前项目不创建任何任务 Worktree。

### .gitignore

包含：

```text
.venv/
__pycache__/
.dca/
.pytest_cache/
...
```

`.dca/worktrees` 会被忽略，不会进入主仓库状态。

### 当前文件写入链

```text
TaskScheduler
  -> SessionSubTaskExecutor
       -> WorkspaceService(self.workspace.root)
       -> ChangeSetManager(self.workspace, write_paths)
       -> SessionConfig(workspace_root=self.workspace.root)
       -> TaskSessionManager
       -> AgentAdapter / tools
```

Coding 当前写入主工作区；`ChangeSetManager` 只限制相对路径，不是 Worktree。

### TaskStore

- SQLite schema version 2（审计时；本次新增 worktree 表升到 3）；
- 表：`task_plans`、`sub_tasks`、`task_events`；
- 状态机与事件未涉及 Worktree。

### Worktree 风险

- 主工作区有未提交修改：从 HEAD 创建会丢失/绕过这些修改；必须拒绝。
- 当前 HEAD 不含 Worktree 代码；即使创建也无法运行新逻辑。
- Windows 路径、盘符、NTFS 大小写、junction 需要严格边界。
- Git 命令必须 argv，不得 shell。
- 不能自动删除有未提交/未跟踪文件的 Worktree。
- 同一 task 重复创建必须复用或拒绝，不能产生多个分支。
- 现有 Scheduler 写并发=1；Worktree 引入后仍不应突破 ResourceManager 的 workspace 锁。

## 设计建议

- `WorktreeManager` 位于 `src/dca/multiagent/worktree.py`；
- `task_worktrees` 独立表，schema 3；
- 每个 Coding 写任务使用 `.dca/worktrees/<task_id>` 和 `dca/task/<task_id>`；
- 只读 Agent 继续使用主工作区；
- Executor 在 Coding 写任务前创建/复用 Worktree，并把它作为 `WorkspaceService` 与 `SessionConfig.workspace_root`；
- 默认 `require_clean_main=True`，主工作区 dirty 时拒绝；
- 创建前检查基线 commit 与必需代码路径；
- 失败/取消/超时保留 Worktree，不自动删除；
- 清理只提供显式 `confirm=True` 接口，拒绝 active/dirty/untracked；
- 当前项目因 dirty + HEAD 不含 015-D，不创建实际任务 Worktree。

## 待验证

- 真实 Windows Git worktree 的 junction/长路径行为；
- 真实 provider 在 Worktree 中的工具运行（本任务只做 Fake Model）；
- 多写任务并行是否应该放宽 Scheduler 写并发（本任务不改 Scheduler）；
- 真实用户仓库的 submodule/LFS 行为。

## 影响现有功能的风险

- Coding 任务在非 Git 工作区或 dirty 主工作区会失败，需要明确错误；
- Worktree 内 `.dca`/Session 生命周期路径与主工作区不同；
- Worktree 与主工作区 Python 源码是否一致取决于 baseline；
- 未实现自动合并，Worktree 结果需要人工处理；
- 不能自动清理，避免误删。
