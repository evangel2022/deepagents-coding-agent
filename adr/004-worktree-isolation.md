# ADR 004 · Coding Agent 使用 Git Worktree 隔离

- 状态：Accepted
- 日期：2026-10-31
- 相关：Task 015-E

## 背景

多个 Coding Agent 共享同一工作区时会互相覆盖文件，`ChangeSetManager` 只能限制
相对写入路径，不能提供独立文件树。Task 015-E 需要在不重写 Scheduler、不实现自动
合并的前提下，让每个 Coding 写任务有独立可写工作区。

## 决策

- 每个 Coding 写任务使用独立 Git Worktree：
  - 目录：`<repo>/.dca/worktrees/<task_id>`
  - 分支：`dca/task/<task_id>`
- `WorktreeManager` 通过 argv 调用 Git，不使用 shell；
- Worktree 路径限制在 `.dca/worktrees` 下；
- 默认要求主工作区干净（`require_clean_main=True`）；
- 从明确的 commit 基线创建，并检查必需的代码路径；
- Research/Test/Review 继续使用主工作区只读访问；
- 失败/取消/超时保留 Worktree，不自动删除；
- 不实现自动 Diff 合并/ReviewManager。

## 备选方案

1. 复制整个工作区：简单但无法利用 Git 分支，磁盘/一致性差。
2. 沙箱 overlay：Windows 本地复杂，超出本阶段。
3. 单工作区串行：不会覆盖，但无法并行 Coding。保留为无 Git 时的降级行为。
4. Git Worktree：本次选择，基于本机 Git 2.56，Windows 可用。

## 风险

- 主工作区 dirty 时拒绝 Coding，用户需要先提交/清理；
- 基线必须包含 Worktree 代码，否则无法运行新逻辑；
- Worktree 内 Session `.dca` 与主工作区分离；
- 无自动合并，结果需人工处理；
- Windows junction/长路径/submodule 未全面验证；
- 清理必须人工确认且拒绝 dirty/untracked。

## 回滚

- 不传 `worktree_manager` 时 Executor 保留原主工作区行为；
- 可配置 `require_clean_main=False` 和自定义 `worktrees_root`；
- Worktree 记录/目录不会自动删除；
- 回滚代码不影响 TaskStore schema 的只增表。

## 证据

- `src/dca/multiagent/worktree.py`
- `tests/unit/test_worktree.py` 使用真实临时 Git 仓库和真实 `git worktree`
- `docs/TASK015E_ARCHITECTURE.md`
