# 多 Agent 协作（受控最小实现）

## 目标与边界

当前实现的是**受控、可审计的多 Agent 调度**，不是让多个模型自由互相修改文件。

角色：

- Research：只读分析，工具 `read_file/search/codebase`；
- Coding：只能在显式 `write_paths` 内写，工具 `read_file/search/codebase/edit_file`；
- Test：只读 + `run_tests`，不直接写生产文件；
- Review：只读，不拥有修改权限；
- 主协调器：分解、依赖排序、并发控制、结果验收、报告未完成项。

## 真实调用链

```text
TUI /team <task>
  -> TuiController.run_team
  -> decompose_minimal
  -> TaskScheduler
      -> SessionSubTaskExecutor (ThreadPoolExecutor worker)
          -> TaskSessionManager.run
          -> ToolContext(allowed_tools=role tools,
                         write_scope=ChangeSetManager,
                         read_only=role != coding)
          -> AgentAdapter -> create_deep_agent
  -> MultiAgentCoordinator validation
  -> TUI /tasks 显示真实状态
```

每个子任务是一个真实的 Session/Turn，具有自己的工具白名单和 `read_only` 设置。
Research/Review/Test 的 `edit_file` 不进入工具节点；Coding 的写入再经
`ChangeSetManager` 的 `write_paths` 检查。

## DeepAgents 子 Agent 机制调查

DeepAgents 0.7.32 暴露了：

- `deepagents.SubAgent`（name/description/tools/model/system_prompt/permissions 等）
- `create_deep_agent(subagents=...)`
- 主 Agent 的 `task` 工具

但当前 `AgentAdapter`：

- 明确禁用 `GeneralPurposeSubagentProfile`；
- 用 `_NoBuiltinFilesystemMiddleware` 移除 DeepAgents 内置文件工具；
- 校验工具节点只含 DCA 六个工具。

因此本次没有直接启用 `task` 工具，而是复用 DeepAgents `create_deep_agent` 和现有
Session/AgentAdapter 来创建每个受限子 Agent。这样审批、工具白名单、写范围、Session
记录和 TUI 事件都能保持一致。DeepAgents `task` 委派本身未在本项目启用。

## 任务模型

`SubTask` 字段：

```text
task_id, parent_task_id, title, objective, task_type, input_context,
dependencies, assigned_agent, allowed_tools, workspace_id,
read_paths, write_paths, status, attempt_count, timeout_s,
estimated_budget, actual_usage, result, error, verification_evidence
```

状态：

```text
pending -> ready -> running -> succeeded
                           -> failed
                           -> cancelled
                           -> needs_review
        blocked（依赖失败）
```

`validate_tasks()` 检查：

- task_id 唯一；
- 依赖存在、不能依赖自身、无循环依赖；
- 同一共享工作区中共享 write path 的写任务必须有依赖关系，否则 `TaskConflictError`；
- 角色写权限：Research/Review/Test 不能声明 write_paths；
- `allowed_tools` 必须是该角色允许工具的子集。

## 调度与并发

`TaskScheduler`：

- `ThreadPoolExecutor(max_workers=max_concurrency)`；
- 只调度依赖全部 `succeeded` 的 `ready` 任务；
- 共享工作区写任务默认 `max_write_concurrency=1`，读任务可并行；
- 超时：取消 token + 标记 `cancelled`，但底层模型/线程可能无法立即中断；
- 取消整组/单任务事件会驱动 `CancelToken`；
- 有限重试：仅 `retryable=True`，最多 `max_retries`；鉴权/权限/参数错误不重试；
- 总调用上限、总超时、任务数上限；
- 依赖失败时后继任务进入 `blocked`，不会跳过前置任务。

### AgentRegistry / ResourceManager（Task 015-C）

- `AgentRegistry` 提供四角色 `AgentProfile`；`allowed_tools` 必须是
  `ROLE_TOOLS[role]` 子集，禁用/能力不匹配时 Executor 不启动模型；
- `ResourceManager` 在 Executor 启动 Agent 前申请：
  - 全局并发、只读并发、写并发、每 Agent 并发；
  - 同一 workspace 写锁；
  - 等待支持 `CancelToken` 与 timeout；
- `TaskScheduler` 仍负责依赖、worker 池和既有并发上限；ResourceManager 负责运行期
  资源策略与 workspace 锁，两者不共享第二套调度队列；
- 写任务共享工作区时仍互斥；只读任务不获取 workspace 写锁。

详见 `docs/TASK015C_ARCHITECTURE.md`。

TaskMonitor：

- `/monitor` 打开任务监控中心；
- 计划/子任务/依赖/失败/时间来自 TaskStore；
- Agent/资源来自 AgentRegistry/ResourceManager；
- 资源事件写入 TaskEvent，可查看历史；
- 手动 Refresh 或 `r`；没有实时推送。

详见 `docs/TASK015D_ARCHITECTURE.md`。

Git Worktree：

- Coding 写任务使用 `.dca/worktrees/<task_id>` 和 `dca/task/<task_id>`；
- Research/Test/Review 继续主工作区只读；
- 主工作区 dirty 或基线不含所需代码时拒绝创建；
- 不自动合并、不自动删除；
- 详见 `docs/TASK015E_ARCHITECTURE.md`。

## 结果验收

`MultiAgentCoordinator` 不只接受自然语言“已完成”：

- 检查成功状态；
- Coding 任务必须有实际 `files_changed`；
- Test 任务必须有实际 `tests_run`；
- 检查 write path 实际存在；
- 汇总 `conflicts` / `unverified`；
- 任一未验证则不把团队标记为 accepted。

## TUI

```text
/team <task>   运行最小 Research -> Coding -> Test -> Review 计划
/tasks         显示最近一次团队任务状态
/allow <file>  为 Coding 任务提供显式 write path
```

`/team` 没有 write path 时只运行 Research，不进行共享工作区写入。

## 已知限制

1. 没有独立 Git worktree；共享工作区写任务被强制串行，不做并行写。
2. Research/Test/Review 的 read-only 通过工具白名单 + `read_only` 实现；不是 OS 沙箱。
3. 取消运行中的模型调用是 best-effort；超时/取消后底层线程可能仍短暂运行。
4. 没有真实 token/费用计数；`actual_usage.available=False`，不伪造精确值。
5. 没有 TUI 单任务取消/重试按钮；当前只能 Ctrl+C 取消整组，`/tasks` 查看。
6. 没有用真实 DeepSeek/OpenAI 跑完整团队；测试使用 ScriptedModel/fake executor。
7. 没有启用 DeepAgents 原生 `task` 工具；原因见上。
8. 没有独立 worktree 变更整合；共享工作区写任务串行，冲突预检在任务规划阶段。
