# AGENTS.md · 本仓库对 AI 编码代理的作业规范

> 本文件是**给 AI 编码代理**（以及人类贡献者）的强制规范。
> 违反其中任何一条，PR 应被拒绝，无论功能是否“能用”。

---

## 1. 项目是什么

一个独立的 AI 编程 Agent 产品：

- 引擎：DeepAgents + LangGraph（Python）
- 第一版客户端：CLI
- 第一版执行环境：Windows 本机工作区
- 能力：理解代码库、改文件、跑命令、跑测试、汇报结果

**当前状态：v0.2.0 最小执行内核 + 生命周期持久化已实现**（2026-10-28）。代码在 `src/dca/`，测试在 `tests/`；
327 tests passed，覆盖率 85%。仓库记录过一次 DeepSeek 真实模型 smoke（2026-10-28，历史记录，本次未复验；
见 README §7.2）；其他 provider 与自动化真实模型 e2e 未验证；Session/Turn/审批 SQLite 持久化与
LangGraph checkpoint/显式 resume 已实现；代码库地图/检索/上下文与 `codebase` 工具已实现；
代码修改/范围控制/Diff 审查/验证/有限修复工作流已实现；shell/network 风险门、拒绝指纹、
敏感 env/路径保护与 `requires_isolation` fail-closed 已实现；Textual TUI、条件式
token 流、Windows Credential Manager 模型配置、DeepSeek provider/键盘模型菜单、
受控多 Agent 调度、TaskPlan/SubTask/TaskEvent SQLite 持久化、
AgentRegistry 身份/权限配置、ResourceManager 并发/工作区锁、TaskMonitor
监控/资源事件与 Git Worktree Coding 隔离已实现
（真实 DeepSeek 连接/工具调用与真实团队 e2e 未验证）；guard 图节点、L0、
OS/网络隔离、`apply_patch` 等仍未实现，详见 `README.md` §9–§10。

---

**适用范围**：在本仓库内进行任何代码或文档改动的 AI 代理与人类贡献者。
**不适用**：`E:\codex-research`（只读研究目录，其规范另见该目录）。

---
## 2. 动手之前必须按顺序读

| 顺序 | 文件 | 为什么 |
|---|---|---|
| 1 | `adr/001-engine-choice.md` | 引擎决策、假设 A1–A6、退出条件 E-1–E-5 |
| 2 | `ARCHITECTURE.md` | 9 个模块的边界与**依赖方向硬规则 R1–R6** |
| 3 | `SECURITY.md` | 允许/拒绝/审批/异常四条路径、安全等级 |
| 4 | `specs/agent-execution-loop.md` | 执行闭环状态机与取消语义 |
| 5 | `specs/workspace-and-tools.md` | 6 个工具的输入输出与失败语义 |
| 6 | `TESTING.md` | 什么算“测过了” |

研究依据在 `E:\codex-research`（只读）。**不要在未读的情况下引用 Codex 行为。**

---

## 3. 证据规则（最重要）

### 3.1 四种标签，必须用对

| 标签 | 什么时候用 | 反例 |
|---|---|---|
| 〔证据〕 | 你**亲自**在 `E:\codex-research` 的文档里查到，且能指出 commit + 章节 | 凭印象说“Codex 是这样做的” |
| 〔决策〕 | 这是**我们的选择**，已写进 ADR | 把决策写成“事实” |
| 〔计划〕 | **尚未实现** | 文档写“已实现 X”但仓库里没有 |
| 〔待验证〕 | 你有理由相信但**没有证据** | 把假设写成〔证据〕 |

### 3.2 禁止事项（不是建议）

1. **禁止虚构 API**。不确定某个函数/参数是否存在，就写“〔待验证〕”，并说明如何验证。
   - DeepAgents / LangGraph 已安装并锁定（`deepagents 0.7.32` / `langgraph 1.2.18`）；
     仍不得凭印象写 API，必须核对本地包源码或官方文档。
2. **禁止虚构命令**。不许在文档里写“运行 `dca foo` 即可”——除非该命令已实现并通过测试。
3. **禁止虚构测试结果**。没跑过就写“未执行”；跑失败就写失败与退出码。
4. **禁止把 skip 写成 pass**。环境缺依赖导致的 skip 必须记录原因。
5. **禁止声称“安全”**。只能声称“实现了某条策略”，并把边界写清楚（见 `SECURITY.md` §2）。
6. **禁止修改 Codex 研究仓库**（`E:\codex-research\upstream\codex` 是只读证据源）。

### 3.3 引用格式

引用 Codex 行为时写成：

```
〔证据〕Codex 的审批是原地阻塞（`session/mod.rs:3156` rx_approve.await）；
见 E:\codex-research\docs\03 §7，commit e344f4b6fc2ae01acc9ec0e3e0d797ffe0c00b85。
```

---

## 4. 架构硬规则（评审逐条检查）

| # | 规则 |
|---|---|
| R1 | 只有 **Tool Layer** 可以调用 Workspace / Execution。Agent Adapter 直接 `open()` 或 `subprocess` 一律拒绝 |
| R2 | 只有 **Permission Service** 可以做 allow/deny/ask 决定。工具内不得写死路径/命令判断 |
| R3 | Workspace / Execution 只能**查询** Permission，不能修改策略或“临时放行” |
| R4 | **EventSystem 不反向调用**任何业务模块（只能被发布） |
| R5 | **Persistence 不反向调用**业务模块；事件由 Session 发，不由 Persistence 发 |
| R6 | **CLI 不直接接触** Workspace / Execution |

违反以上任一条 = 架构违规，即使测试通过也不合并。

---

## 5. 安全红线（涉及执行环境）

1. **默认不越出工作区**：任何文件操作前必须经 `WorkspaceService.resolve()`；
   解析失败或越界 ⇒ 拒绝，不做“尽力而为”。
2. **不信任模型给出的路径**：`..`、绝对路径、`~`、UNC、`\\?\` 一律走 `resolve()`，不得自行拼接。
3. **命令必须是显式 argv**：不要把模型字符串拼成 shell 命令后交给 `shell=True`。
   - 若必须用 shell（例如跑测试命令），必须**先经 Permission 审批**，并把完整命令文本写入审计事件。
4. **环境变量白名单**：默认只注入必要的少量变量；禁止默认全量继承（研究结论 E12：Codex 默认会泄漏）。
5. **取消必须真的停**：取消后要验证进程树已终止；若降级为单进程终止，必须发 `proc.tree_kill_degraded` 事件。
6. **不写工作区之外**：包括日志、缓存、临时文件。原子写临时文件与目标同目录，
   审计日志在 `<workspace>/.dca/sessions/<id>/`（已实现）。
7. **不记录明文密钥**：事件与日志中出现疑似密钥（`KEY`/`TOKEN`/`SECRET`）必须打码。

---

## 6. 什么时候必须停下来问人

| 情形 | 为什么 |
|---|---|
| 需要放宽沙箱/关闭权限检查 | 安全边界变更，必须留痕 |
| 要修改 `ARCHITECTURE.md` 的模块边界或依赖方向 | 属于架构决策，需 ADR |
| 要引入新的第三方依赖（尤其是会执行代码的） | 供应链风险 |
| 要让某个工具“自动重试” | 可能破坏工作区（研究 E9：补丁非原子） |
| 要把〔待验证〕升级为〔证据〕 | 需要给出验证方法与结果 |
| 要删除/重写已有文档的重要章节 | 需说明理由并保留历史 |

---

## 7. 完成定义（Definition of Done）

一个改动只有同时满足以下条件，才算“完成”：

1. **实现**符合 `ARCHITECTURE.md` 的模块边界与 R1–R6。
2. **测试**：新增/更新了测试，且**实际运行过**，结果写入 PR 描述（命令 + 退出码 + 摘要）。
3. **文档**：受影响的 `specs/`、`SECURITY.md`、`ARCHITECTURE.md` 已同步更新。
4. **证据标签**：新增的每一条“Codex 是这样做的”都有 commit + 章节。
5. **不越界**：`git status` 干净，且**未修改** `E:\codex-research\upstream\codex`。
6. **可回滚**：破坏性行为（写文件、跑命令）都有对应的审计事件。

---

## 8. 仓库结构（已实现）

```
E:\deepagents-coding-agent\
├── pyproject.toml / uv.lock / .python-version
├── README.md
├── AGENTS.md / ARCHITECTURE.md / SECURITY.md / DEVELOPMENT.md / TESTING.md
├── adr/
│   ├── 001-engine-choice.md
│   ├── 002-session-persistence.md
│   ├── 003-concurrency-responsibility.md
│   └── 004-worktree-isolation.md
├── specs/
│   ├── agent-execution-loop.md
│   ├── workspace-and-tools.md
│   ├── session-turn-lifecycle.md
│   ├── recovery-and-cancellation.md
│   ├── codebase-indexing.md
│   ├── code-search.md
│   ├── context-builder.md
│   ├── code-change-workflow.md
│   └── security-execution.md
├── docs/
│   ├── CODEBASE-UNDERSTANDING.md
│   ├── CODE_CHANGE_WORKFLOW.md
│   ├── MODEL_CONFIG.md
│   ├── MULTI_AGENT.md
│   ├── TASK_STATE.md
│   ├── TASK015C_AUDIT.md
│   ├── TASK015C_ARCHITECTURE.md
│   ├── TASK015D_AUDIT.md
│   ├── TASK015D_ARCHITECTURE.md
│   ├── TASK015E_AUDIT.md
│   ├── TASK015E_ARCHITECTURE.md
│   ├── TUI.md
│   └── WORKSPACE.md
├── src/dca/                  # 已实现主包
│   ├── cli/
│   ├── session/
│   ├── agent/
│   ├── tools/                # 6 个模型工具 + codebase 子模块
│   ├── workflow/             # 计划、范围、审查、验证、修复、报告
│   ├── tui/                  # Textual App/Controller/审批/Diff/模型/工作区/团队
│   ├── multiagent/           # 任务模型、调度器、子 Agent、状态/存储、Registry/Resources/Worktree
│   ├── model_config.py       # provider×profile、Windows credential、模型工厂
│   ├── workspace_state.py    # 工作区校验、切换、最近列表持久化
│   ├── services/
│   │   ├── workspace.py
│   │   ├── execution.py
│   │   ├── permission.py
│   │   └── policy.py
│   ├── events/
│   └── persistence/          # SQLite Session/Turn/Approval + checkpoint
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── e2e/
│   ├── architecture/
│   └── fixtures/mini_repo/
└── evals/                    # 10 个代码检索评测任务 + 实际结果
```

> 目录与模块已实际创建；未实现项见 `README.md` §9。

---

## 9. 与 Codex 研究的关系

- Codex 研究是**参考**，不是**规范**。我们明确选择了不同的实现（见 `adr/001` §6）。
- 当你想说“照 Codex 那样做”时，先回答：**它解决的是哪个问题？我们现在有同样的问题吗？**
- 已知**不要照抄**的点：
  - 环境变量全量继承（E12）
  - 补丁非原子（E9）
  - 工具入口不统一（E7）
  - Windows 默认无沙箱却不在 UI 标注（E11）
  - 用状态快照当审计（E10）
