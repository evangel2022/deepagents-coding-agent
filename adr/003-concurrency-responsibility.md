# ADR 003 · Scheduler 与 ResourceManager 的并发职责

- 状态：Accepted
- 日期：2026-10-31
- 相关：Task 015-C、Task 015-D

## 背景

现有 `TaskScheduler` 已经包含：

- `ThreadPoolExecutor(max_workers=max_concurrency)`；
- `max_write_concurrency` 与 `_active_writes`；
- 依赖调度、超时、取消、重试和 TaskStore 状态写入。

Task 015-C 增加 `ResourceManager`：

- 全局/只读/写并发；
- 每 Agent 并发；
- workspace 写锁；
- timeout/cancel 等待。

因此存在**双层并发限制**。默认值一致（全局 2、写 1），没有发现突破限制的路径，
但第二层会占用 worker 等待资源。

## 备选方案

### A. 删除 Scheduler 的写限制，只保留 ResourceManager

优点：职责单一。  
风险：需要修改 `TaskScheduler._schedule`、`_handle_result` 和 active_writes 语义；
会改变现有依赖/重试/超时路径，回归风险高。

### B. 删除 ResourceManager 的全局/读写限制，只保留 workspace 锁

优点：不重复限流。  
风险：Registry/Executor 独立使用时失去资源控制；测试和未来 Worktree 需要重做。

### C. 保留两层，明确职责，增加监控（选择）

- Scheduler：依赖、worker 池、既有准入上限；
- ResourceManager：运行期策略、每 Agent 限制、workspace 写锁；
- Executor 在 worker 内申请资源；
- 默认容量对齐；
- Monitor 显示 running/read/write/waiting/locked。

## 选择

选择 C。原因：

1. 不重写 Scheduler；
2. 不破坏 TaskStore/StateMachine；
3. 不引入新调度系统；
4. 资源等待可见；
5. 可在后续阶段以数据为依据收敛。

## 风险

- worker 可能被资源等待占用，降低吞吐；
- 双层限制配置不一致时行为难理解；
- 若 ResourceManager 容量小于 Scheduler，会出现等待但不会死锁。

## 回滚

本决策没有删除任何现有代码。若未来收敛：

1. 先增加配置一致性校验；
2. 把 Scheduler 的 `active_writes` 收敛为 ResourceManager；
3. 保留旧配置解析并做兼容；
4. 全量回归后再删除旧路径。
