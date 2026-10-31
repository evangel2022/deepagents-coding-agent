# Task 015-E 验收报告 · Git Worktree 独立工作区

- 日期：2026-10-31
- 仓库：`E:\deepagents-coding-agent`
- 分支：`main`
- HEAD：`dd9a6d3`
- Git：`2.56.0.windows.3`
- 状态：**实现完成；没有在当前仓库创建任务 Worktree**。

## 1. 实施前审计

见 [docs/TASK015E_AUDIT.md](docs/TASK015E_AUDIT.md)。

已确认：

- 当前工作树包含未提交的 Task 015-B/C/D 修改和未跟踪文件；
- HEAD `dd9a6d3` 不包含本次 Worktree 代码；
- 当前只有主 Worktree；
- `.gitignore` 已忽略 `.dca/`；
- 因此没有从当前 HEAD 创建实际任务 Worktree；
- 所有 Worktree 测试使用独立的临时 Git 仓库。

## 2. 修改文件

### 新增

- [src/dca/multiagent/worktree.py](src/dca/multiagent/worktree.py)
- [tests/unit/test_worktree.py](tests/unit/test_worktree.py)
- [docs/TASK015E_AUDIT.md](docs/TASK015E_AUDIT.md)
- [docs/TASK015E_ARCHITECTURE.md](docs/TASK015E_ARCHITECTURE.md)
- [adr/004-worktree-isolation.md](adr/004-worktree-isolation.md)
- [ACCEPTANCE_TASK015E.md](ACCEPTANCE_TASK015E.md)

### 修改

- [src/dca/multiagent/store.py](src/dca/multiagent/store.py)
  - schema version 3
  - `task_worktrees` 表
  - `save_worktree/get_worktree/list_worktrees/update_worktree_status`
- [src/dca/multiagent/executor.py](src/dca/multiagent/executor.py)
  - `worktree_manager`
  - Coding 写任务使用独立 Workspace/Session
- [src/dca/multiagent/__init__.py](src/dca/multiagent/__init__.py)
  - 导出 Worktree 类型
- [src/dca/tui/controller.py](src/dca/tui/controller.py)
  - TUI Coding 团队创建 WorktreeManager
  - monitor_data 读取 Worktree
- [src/dca/tui/task_monitor.py](src/dca/tui/task_monitor.py)
  - Worktree 列/详情
- [tests/unit/test_task_store.py](tests/unit/test_task_store.py)
  - schema version 3
- [tests/unit/test_task_monitor.py](tests/unit/test_task_monitor.py)
  - Worktree 展示

文档同步：

- `README.md`
- `AGENTS.md`
- `ARCHITECTURE.md`
- `SECURITY.md`
- `TESTING.md`
- `docs/MULTI_AGENT.md`

## 3. 新增类和方法

### Worktree

- `WorktreeProfile`
- `WorktreeInspection`
- `WorktreeStatus`
  - `creating`
  - `active`
  - `completed`
  - `failed`
  - `needs_cleanup`
  - `orphaned`
- `WorktreeManager`
  - `create_worktree`
  - `get_worktree`
  - `list_worktrees`
  - `validate_worktree`
  - `get_worktree_status`
  - `mark_worktree_completed`
  - `mark_worktree_failed`
  - `detect_orphaned_worktrees`
  - `cleanup_worktree`
- 异常：
  - `WorktreeError`
  - `WorktreePathError`
  - `WorktreeGitError`
  - `WorktreeConflictError`
  - `WorktreeBaselineError`
  - `WorktreeDirtyError`
  - `WorktreeTimeout`

### TaskStore

- `save_worktree`
- `get_worktree`
- `list_worktrees`
- `update_worktree_status`

## 4. 实际调用链

```text
TuiController.run_team
  -> MultiAgentCoordinator
       -> TaskScheduler
            -> SessionSubTaskExecutor
                 -> AgentRegistry
                 -> ResourceManager
                 -> WorktreeManager.create_worktree (Coding write)
                      -> git rev-parse / cat-file
                      -> git worktree add -b dca/task/<task_id>
                 -> WorkspaceService(worktree_path)
                 -> ChangeSetManager(worktree, write_paths)
                 -> SessionConfig(workspace_root=worktree_path)
                 -> TaskSessionManager
                 -> AgentAdapter
                 -> mark_worktree_completed / mark_worktree_failed
```

只读 Research/Test/Review 继续：

```text
WorkspaceService(主工作区)
  -> read_only=True
  -> ROLE_TOOLS 只读白名单
```

## 5. TaskStore 数据库变更

Schema version：

```text
2 -> 3
```

新增表：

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

- 旧表不删除、不重建；
- `task_id UNIQUE` 防止同一任务多个 Worktree；
- 重启后可重新发现；
- 状态与目录不一致时标记 `orphaned`，不自动删除。

## 6. Git 命令与安全

实际命令均通过 argv：

```text
git rev-parse --verify <base>^{commit}
git cat-file -e <commit>:<required_path>
git show-ref --verify refs/heads/<branch>
git worktree add -b dca/task/<task_id> <path> <commit>
git worktree list --porcelain
git status --porcelain --untracked-files=all
git worktree remove <path>
```

- `shell=False`；
- 固定 `cwd=repo_root`；
- 超时；
- 捕获 stdout/stderr/returncode；
- 路径限制 `.dca/worktrees`；
- task_id/branch 正则；
- 不覆盖已有目录/分支；
- 主工作区 dirty 默认拒绝；
- 不自动删除 Worktree。

## 7. Windows 路径处理

- `Path` + `os.path.normcase` + `os.path.commonpath`；
- Worktree 路径必须在 `.dca/worktrees` 下；
- Git argv 直接接受 Windows 路径；
- 不使用 shell 拼接；
- 测试使用真实 Windows 临时仓库和真实 `git worktree`。

## 8. 测试

### Worktree 真实 Git 测试

```text
.\.venv\Scripts\python.exe -m pytest tests/unit/test_worktree.py -q
14 passed
```

覆盖：

1. 成功创建 Worktree；
2. 独立分支；
3. 两个任务独立工作区；
4. 同名文件不互相覆盖；
5. 同任务复用；
6. 目录冲突；
7. 分支冲突；
8. 无效 commit；
9. 缺失基线代码；
10. Git 命令失败；
11. Git 超时；
12. 进程恢复/重新发现；
13. 孤立 Worktree 检测；
14. 未提交修改保护；
15. 未跟踪文件保护；
16. 路径/task_id 越界；
17. Executor Coding 只在 Worktree 写入；
18. 主工作区 dirty 拒绝；
19. 人工清理确认；
20. TaskStore 持久化。

### 其他新增/回归

```text
TaskStore: 17 passed
Registry/Resource: 15 passed
TaskMonitor: 4 passed
Worktree: 14 passed
```

### 原回归

```text
.\.venv\Scripts\python.exe -m pytest -q --ignore=tests/unit/test_task_store.py --ignore=tests/unit/test_registry_resources.py --ignore=tests/unit/test_task_monitor.py --ignore=tests/unit/test_worktree.py
277 passed
exit 0
```

### 全量

```text
.\.venv\Scripts\python.exe -m pytest -q
327 passed, 0 skipped
exit 0
```

### 静态检查

```text
ruff format --check src tests
112 files already formatted
exit 0

ruff check src tests
All checks passed!
exit 0

mypy src
Success: no issues found in 71 source files
exit 0
```

覆盖率：

```text
TOTAL 85%
multiagent/worktree.py 87%
multiagent/store.py 91%
tui/task_monitor.py 93%
```

## 9. 未完成事项

- 没有自动 Diff 合并；
- 没有 ReviewManager；
- 没有自动清理按钮；
- 没有实时 Worktree 事件推送；
- Worktree 内 `.dca` 与主工作区独立；
- 未验证 Windows junction/长路径/submodule/LFS；
- 真实 provider 未验证，全部是 Fake Model；
- 主工作区 dirty 时 Coding 会拒绝，用户必须先提交/清理；
- 当前项目 HEAD 不含 015-E，实际运行 Coding 团队会明确拒绝从该基线创建。

## 10. 下一阶段建议

- 增加人工 Worktree 合并/审阅流程；
- 在真实提交后的基线验证完整 E2E；
- 引入 Worktree 事件到 TaskMonitor；
- 评估 Scheduler 写并发与 Worktree 并行的关系；
- 不提前实现自动合并或 ReviewManager。
