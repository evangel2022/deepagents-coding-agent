# Task 015-E 架构 · Git Worktree 独立工作区

## 1. 范围

本阶段实现：

- `WorktreeManager`；
- `WorktreeProfile` / `WorktreeStatus`；
- `task_worktrees` SQLite 表；
- Coding Executor 的 Worktree 集成；
- TaskMonitor Worktree 只读展示；
- 创建、验证、异常检测、人工清理生命周期。

不实现：

- 自动 Diff 合并；
- ReviewManager；
- 自动删除 Worktree；
- Worktree 实时事件总线；
- 改写 TaskScheduler。

## 2. 调用链

```text
TuiController /team
  -> MultiAgentCoordinator
       -> TaskScheduler
            -> SessionSubTaskExecutor
                 -> AgentRegistry
                 -> ResourceManager
                 -> WorktreeManager.create_worktree (Coding write only)
                      -> git rev-parse / cat-file
                      -> git worktree add -b dca/task/<task_id> ...
                 -> WorkspaceService(worktree.path)
                 -> ChangeSetManager(worktree workspace, write_paths)
                 -> SessionConfig(workspace_root=worktree.path)
                 -> TaskSessionManager
                 -> AgentAdapter / tools
                 -> ResourceLease.release
            -> TaskStore.update_task_status
  -> TaskMonitorScreen
```

只读 Agent：

```text
Research/Test/Review
  -> 主 WorkspaceService
  -> 现有只读 allowed_tools / read_only
```

## 3. WorktreeProfile

```python
@dataclass(frozen=True)
class WorktreeProfile:
    worktree_id: str
    plan_id: str
    task_id: str
    agent_id: str
    workspace_path: str
    branch_name: str
    base_commit: str
    status: WorktreeStatus
    created_at: str
    updated_at: str
    last_error: str = ""
```

状态：

```text
creating -> active
active -> completed
active -> failed
active -> needs_cleanup
active -> orphaned
```

当前实现创建成功后直接 `active`；失败/取消/超时标记 `failed`，保留目录。

## 4. SQLite schema

Schema version 3，新增独立表：

```sql
task_worktrees(
  worktree_id TEXT PRIMARY KEY,
  plan_id TEXT NOT NULL,
  task_id TEXT NOT NULL UNIQUE,
  agent_id TEXT NOT NULL,
  workspace_path TEXT NOT NULL,
  branch_name TEXT NOT NULL,
  base_commit TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_error TEXT NOT NULL DEFAULT ''
)
```

- `task_id UNIQUE` 防止同一任务多个 Worktree；
- 不修改 `sub_tasks` 既有字段；
- 进程重启可通过 `TaskStore.list_worktrees()` 重新发现；
- 数据库与 Git 不一致时 `detect_orphaned_worktrees()` 标记 `orphaned`，不自动删除。

## 5. Git 安全策略

实际命令全部是 argv：

```text
git rev-parse --verify <commit>^{commit}
git cat-file -e <commit>:<required_path>
git show-ref --verify refs/heads/<branch>
git worktree add -b <branch> <path> <commit>
git worktree list --porcelain
git status --porcelain --untracked-files=all
git worktree remove <path>
```

限制：

- `shell=False`；
- 固定 `cwd=repo_root`；
- `timeout_s`；
- 捕获 stdout/stderr/returncode；
- 路径限制在 `.dca/worktrees`；
- task_id 正则、branch 正则；
- 不覆盖已有目录/分支；
- 默认要求主工作区 clean；
- 不自动删除 Worktree。

## 6. 基线保护

- 默认 `require_clean_main=True`；
- 读取 `git rev-parse` 得到真实 commit；
- `baseline_required_paths` 使用 `git cat-file -e` 检查；
- 当前未提交 Task 015-E 代码不在 HEAD 时，从当前 HEAD 创建会被拒绝；
- 当前项目有未提交修改，因此本任务没有在当前仓库创建实际任务 Worktree。

## 7. Windows 路径

- 使用 `pathlib.Path` / `os.path.normcase` / `commonpath`；
- 路径位于仓库内才允许；
- Git argv 原生支持 Windows 路径；
- 不拼接 shell；
- Worktree 根目录默认 `.dca/worktrees`，被 `.gitignore` 忽略。

## 8. 生命周期和清理

- 创建 → active；
- 完成 → completed；
- 失败/取消/超时 → failed；
- 异常/目录缺失 → orphaned；
- 清理仅 `cleanup_worktree(task_id, confirm=True)`；
- active/dirty/untracked 拒绝；
- 不自动删除。

## 9. TaskMonitor

新增列/详情：

- worktree_id；
- workspace_path；
- branch_name；
- base_commit；
- worktree_status；
- last_error。

数据来自 `task_worktrees`，不是假数据。

## 10. 当前限制

- 无自动合并；
- 无 ReviewManager；
- 未验证真实 provider；
- 未验证 Windows junction/长路径/submodule；
- Worktree 内 `.dca` 与主工作区独立；
- 多个 Coding 同时写仍受 Scheduler/ResourceManager 写并发限制。
