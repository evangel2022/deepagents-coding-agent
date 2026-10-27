# ADR 001 · 引擎选型：DeepAgents + LangGraph

- 状态：**已接受（Accepted）**，但带明确的验证前置条件与退出条件
- 决策日期：2026-10-28
- 决策者：项目负责人
- 关联文档：`ARCHITECTURE.md`、`SECURITY.md`、`specs/agent-execution-loop.md`、`specs/workspace-and-tools.md`
- 研究依据：`E:\codex-research`（OpenAI Codex 官方源码研究，commit `e344f4b6fc2ae01acc9ec0e3e0d797ffe0c00b85`）

---

**适用范围**：引擎选型的理由、复用边界、必须由 OS 保障的能力、风险与退出条件；作为后续 ADR 的上位决策。
**不适用**：具体实现细节（见 `ARCHITECTURE.md` 与 `specs/`）。

---
## 标签约定（本文档及全套工程文档通用）

| 标签 | 含义 | 允许的表述强度 |
|---|---|---|
| 〔证据〕 | 由 Codex 官方源码研究**实际证实**（附 commit + 研究文档章节） | “Codex 的实现是……” |
| 〔决策〕 | 本项目**当前的设计选择**，可被后续 ADR 推翻 | “我们决定……” |
| 〔计划〕 | **尚未实现**的功能或模块 | “计划实现……” |
| 〔待验证〕 | 当前证据不足的**假设**，必须验证后才能当事实用 | “我们假设……” |

> 强制规则：**不允许**把〔计划〕写成“已实现”，**不允许**把〔待验证〕写成〔证据〕。
> 详见 `AGENTS.md` 的证据规则。

---

## 1. 背景

### 1.1 我们要做什么

一个**自主 AI 编程 Agent**：

- 核心引擎：DeepAgents + LangGraph
- 第一版客户端：CLI
- 第一版执行环境：**Windows 本机工作区**
- 能力：理解代码库、改文件、跑命令、跑测试、汇报结果

### 1.2 研究已经建立了什么（事实基础）

以下结论来自对 Codex 源码的逐行研究，**不是**本文档作者的推测：

| 编号 | 已证实的事实 | 证据位置 |
|---|---|---|
| E1 | Codex 的 Turn 执行是**三层循环**：任务层（`RegularTask::run`）→ 单轮（`run_turn`）→ Step（内层 `loop`），采样重试还另有一层 | `docs/03` §4（`tasks/regular.rs:115-135`、`session/turn.rs:473`、`:1778`） |
| E2 | 模型要不要再跑一轮，由 `needs_follow_up = 工具被派发 \|\| end_turn==Some(false) \|\| 有排队输入` 决定 | `docs/04` §7（`session/turn.rs:622`、`:3254-3256`、`stream_events_utils.rs:369`） |
| E3 | 每次工具调用**立即** `tokio::spawn` 成独立任务，结果按调用顺序回收 | `docs/04` §4（`tools/parallel.rs:265`、`session/turn.rs:3436-3446`） |
| E4 | 工具结果通过**写回会话历史**回到模型，下一次请求由历史投影而来；不存在“手动拼装 tool result”的代码 | `docs/04` §6（`session/turn.rs:2624-2629`、`:1784-1787`） |
| E5 | 审批是**原地阻塞**：注册 `oneshot` → 发事件 → `await`；发送端被丢弃即视为 `Abort` | `docs/03` §7（`session/mod.rs:3089/3095/3156`、`state/turn.rs:91`） |
| E6 | 取消是**独立路径**：`cancel()` → 100ms 优雅窗口 → `abort()` → 写中断标记 → `TurnAborted` | `docs/03` §6（`tasks/mod.rs:962-1077`） |
| E7 | 工具执行入口**不统一**：`exec_command` 的 orchestrator 在进程管理器内部，`apply_patch` 的在 handler 内部 | `docs/04` §5（`unified_exec/process_manager.rs:1533`、`handlers/apply_patch.rs:592`） |
| E8 | Codex **没有** `read_file` 工具；模型靠 shell 读文件 | `docs/06` §7（`tools/spec_plan.rs:1265-1441`） |
| E9 | 补丁应用**非原子**，部分成功后失败会留下改动（官方注释承认） | `docs/06` §10（`apply-patch/src/lib.rs:454-466`、`tools/suite/tool.rs:378`） |
| E10 | 持久化是**事件序列**（JSONL rollout，可重放）+ SQLite 索引 | `docs/03` §9（`history/src/lib.rs:215`、`thread-store/src/store.rs:129`） |
| E11 | **Windows 默认没有 OS 沙箱**（`WindowsSandboxLevel::default()==Disabled`），但受限 profile 下未命中规则的命令会被强制审批/拒绝 | `docs/07` §11（`config_types.rs:292-302`、`exec_policy.rs:792-813`） |
| E12 | 环境变量默认**不脱敏**（`inherit: All` + `ignore_default_excludes: true`） | `docs/07` §4（`config_types.rs:261-272`） |
| E13 | 网络限制是**代理 + OS 双层**（Linux seccomp / macOS seatbelt / Windows 死代理+防火墙），但 **MCP 与托管工具不受约束** | `docs/07` §9（`seccomp.rs:203-234`、`rmcp_client.rs:1480-1495`） |
| E14 | 工具任务的**进程树回收**在 Windows 上是 best-effort（Job Object 优先，否则单 pid） | `docs/07` §7（`pipe.rs:75-81`、`:184-207`） |
| E15 | 测试方面：**本研究未执行任何 Rust 测试**（无工具链），因此 Codex 行为无一是“测试证实” | `docs/00` §3、`evidence/test-results.md` §11 |

### 1.3 研究**没有**建立什么（必须承认的空白）

| 空白 | 影响 | 后续 |
|---|---|---|
| DeepAgents / LangGraph 在研究阶段**未安装、未运行** | 当时框架 API 引用是**文档级**，不是运行验证 | 2026-10-28 已安装 0.7.32 并验证 A1/A2（见 §7） |
| Codex 的 Windows 沙箱**实际拦截能力**未验证 | 不能照抄其 Windows 方案作为“已证明可用” | `evidence/open-questions.md` Q40 |
| Windows 进程树回收可靠性未验证 | 不能假设“取消即杀干净” | Q41 |
| Codex 的 `.git` 等元数据保护**只防写** | 不能声称“Codex 保护了凭据文件” | `docs/06` §5 |
| 测试**零执行** | 我们没有任何“Codex 行为经测试证实”的结论 | §1.1 的 E1–E14 强度均为“源码证实” |

---

## 2. 决策

> **D1（主决策）**：使用 **DeepAgents（`create_deep_agent`）+ LangGraph 运行时**作为 Agent 引擎，
> 但**不把安全边界与工具副作用托付给框架**；应用层自建 Workspace / Execution / Permission / Event 四个服务，
> 框架只负责“模型 ↔ 工具”的编排与状态机。

拆分为 6 个子决策：

| 编号 | 决策 | 理由（含证据） |
|---|---|---|
| D1.1 | **复用 LangGraph 的图执行与 checkpoint**，用条件边表达“要不要再来一轮” | E2 表明 Codex 的循环判据本质是“状态 → 下一动作”，与条件边同构；自研无需手写 `loop` |
| D1.2 | **不使用 LangGraph `interrupt()` 做“原地阻塞审批”**，改为**独立 guard 节点** | E5 说明 Codex 是原地阻塞（恢复不重跑）；而 LangGraph `interrupt()` 恢复时**节点从头重跑**（`docs/04` 附录 A·R2），语义不同，混用会导致重复执行 |
| D1.3 | **自建工具层**（薄封装），不直接依赖 DeepAgents 内置文件工具 | DeepAgents 的 `permissions=` **不覆盖沙箱后端的 `execute`**（`docs/04` 附录 A·R3 + 官方文档明示）。若混用，会出现“文件工具受控、shell 不受控”的裂缝 |
| D1.4 | **持久化双轨**：checkpoint（恢复运行）+ 追加式事件日志（审计/回放） | E10 表明 Codex 的 rollout 是**事件流**；LangGraph checkpoint 是**状态快照**（`docs/04` 附录 A·R1），二者不能互相替代 |
| D1.5 | **安全分级透明化**：MVP 只承诺“审批 + 路径策略 + 审计”，并在 UI/文档中明确“**不是** OS 硬隔离” | E11 表明 Codex 在 Windows 默认也无硬隔离；E15 表明我们无法验证更复杂方案。**宁可如实说明，也不制造安全错觉** |
| D1.6 | **MVP 单 Agent 串行**，不做多 Agent 并发 | 与 E3 的并发语义、E14 的回收风险叠加会显著放大复杂度；首版无收益 |

---

## 3. 直接复用（框架提供）

> 全部为〔决策〕+ 文档依据；2026-10-28 已在 `deepagents 0.7.32` 上验证最小图与工具调用（见 §7 A1/A2）。

| 能力 | 复用方式 | 依据 |
|---|---|---|
| Agent 编排与工具调用循环 | `create_deep_agent(...)` 产出的图 | 官方文档：Deep Agents overview（tools/loop） |
| 图执行 + checkpoint | `compile(checkpointer=...)`，`thread_id` 作为会话键 | 官方文档：LangGraph Persistence |
| 流式事件 | `graph.stream_events(..., version="v3")` 的 typed projections | 官方文档：LangGraph Interrupts / persistence |
| 中断（HITL） | `interrupt()` + `Command(resume=...)` | 官方文档：LangGraph Interrupts |
| 上下文压缩 | DeepAgents 内置 summarization / offloading | 官方文档：Deep Agents overview |

**明确不复用**：DeepAgents 的内置文件工具（`read_file`/`write_file`/`edit_file`/`ls`/`glob`/`grep`/`delete`）
与 `execute` —— 原因见 D1.3（权限不覆盖 `execute`，导致审计与策略分裂）。

> 若后续验证发现“自建工具层”成本过高，可重新评估；但**必须**解决“execute 不受 permissions 约束”这一裂缝（见 §6 退出条件）。

---

## 4. 应用层必须实现的能力

| 编号 | 能力 | 为什么框架不够 | 关联模块 |
|---|---|---|---|
| A1 | **工具层**（read/write/edit/apply_patch/shell/run_tests） | 需要统一审计 + 统一策略；D1.3 | Workspace Service、Execution Service |
| A2 | **路径策略**（工作区边界、受保护路径、symlink 处理） | 框架 permissions 只覆盖文件工具 | Workspace Service + Permission Service |
| A3 | **权限决策与审批流**（allow/deny/ask + 规则） | 需要与 `tool_call_id` 绑定，避免“批准 A 执行 B” | Permission Service |
| A4 | **审批节点**（独立图节点） | LangGraph `interrupt()` 的重跑语义要求“副作用后置” | Agent Adapter + specs/agent-execution-loop |
| A5 | **进程管理**（超时、取消、进程树回收、输出截断） | 框架不提供 OS 级进程语义 | Execution Service |
| A6 | **事件系统**（进度、审计、可回放） | checkpoint 是快照，不是事件流 | Event System + Persistence |
| A7 | **环境变量脱敏** | E12 表明 Codex 默认不脱敏；我们不能照抄 | Execution Service |
| A8 | **原子化多文件编辑** | E9 表明 Codex 非原子；我们需要回滚能力 | Workspace Service |
| A9 | **CLI 交互**（流式输出、审批 UI、取消） | 框架无关 | CLI |

---

## 5. 必须由 OS / 独立执行器保障的边界

> **判断标准**：应用层代码能否拦住“模型生成的任意子进程”？不能 ⇒ 必须 OS。

| 边界 | 能否应用层实现 | 必须谁来做 | 依据 |
|---|---|---|---|
| 文件系统读写边界 | **不能**（`python -c "open(...)"` 可绕过） | OS 沙箱 / 容器 / 受限令牌 | `docs/07` §1、`docs/11` §4.4 |
| 网络边界 | **不能**（子进程可无视代理 env） | OS 过滤（防火墙/WFP）或网络命名空间 | E13、`docs/07` §9 |
| 进程树终止 | **不能**（依赖 OS 能力） | Job Object（Windows）/ 进程组（Unix） | E14 |
| 权限最小化 | 部分（不提权运行是应用层能做的） | OS 账户/令牌 | `docs/07` §11 |
| 凭据隔离 | 部分（脱敏 env 是应用层） | OS 账户隔离 | E12 + `docs/07` §9 补充 |

**MVP 的诚实定位**：只做“**审批 + 路径策略 + 审计**”这一档，并在启动时**明确打印当前安全等级**
（`--security-level approval-only` 之类），不宣称“沙箱”。
硬隔离作为后续里程碑（见 §8）。

---

## 6. 与 Codex 的关键差异

| 维度 | Codex（〔证据〕） | 我们（〔决策〕） | 差异带来的做法 |
|---|---|---|---|
| 语言/运行时 | Rust，自建 Session/Turn/Step 三层循环 | Python + LangGraph 图 | 用条件边替代内层 `loop`；用 `State` 替代 `Session` 大对象 |
| 循环判据 | `needs_follow_up`（E2） | 条件边：`has_tool_calls or end_turn==false or pending_input` | 判据必须显式写在边函数里并可单测 |
| 工具并发 | 每次调用 `tokio::spawn`（E3） | MVP **串行** | 先正确后并发；并发留待后续 ADR |
| 工具结果回传 | 写回历史后重建请求（E4） | LangGraph `messages` 累积 | 不要在工具节点里手动拼 message，依赖 state reducer |
| 审批 | 原地阻塞（E5） | 独立 guard 节点 + `interrupt()` | **必须**保证 guard 之前的节点无副作用 |
| 取消 | cancel token + 100ms + abort（E6） | `asyncio` 取消 + 进程终止 + 审计事件 | 需显式验证“取消后进程树消失” |
| 文件读取 | 无 `read_file`，靠 shell（E8） | **提供 `read_file` 工具** | 更可控的审计与截断；不照抄 |
| 编辑原子性 | 非原子（E9） | **要求原子/可回滚** | 写临时文件 + 全部成功后替换 |
| 持久化 | rollout 事件 + SQLite（E10） | checkpoint + JSONL 事件日志 | 审计走事件日志，恢复走 checkpoint |
| Windows 安全 | 默认无沙箱 + 强制审批（E11） | 同档起步，但**如实标注等级** | 不做“假装安全”的 UI |

---

## 7. 假设与验证（Assumptions，2026-10-28 更新）

> 每条都必须有“验证方法 + 失败时的后果”。**未验证前不得写成事实。**

| 编号 | 假设 | 验证结果 | 状态 |
|---|---|---|---|
| **A1** | DeepAgents / LangGraph 能在本机 Python 环境安装并跑通最小图 | 已安装 `deepagents 0.7.32` / `langgraph 1.2.18`；fake model 最小图与工具调用通过 | ✅ 已验证 |
| **A2** | `create_deep_agent` 允许**完全替换**文件工具（不注入内置文件工具） | `excluded_tools` 只隐藏模型 schema，工具节点仍有内置入口；自定义 `FilesystemMiddleware`（无内置工具）+ 工具节点对象校验可完全移除 | ⚠️ 原假设不成立，已用替代方案实现 |
| **A3** | LangGraph `interrupt()` 的“节点重跑”可通过 guard 节点规避 | 本版不使用 `interrupt()`/checkpoint；改为 Tool Layer 同步审批 | 未验证（不适用） |
| **A4** | 可通过 `ctypes` 调用 Windows Job Object 绑定子进程 | `src/dca/services/execution.py` 已实现；超时/取消心跳测试通过 | ✅ 部分验证（孙进程未单独断言） |
| **A5** | 可用 append-only JSONL 作为审计日志，且不影响性能 | 已实现并测试 JSONL/打码；未做 10k 压测 | ⚠️ 功能验证，性能未验证 |
| **A6** | `pytest` + fake model 能确定性驱动整个循环 | `tests/support.py::ScriptedModel` 驱动 Adapter/Session 全链路 | ✅ 已验证 |

---

## 8. 风险、替代方案与退出条件

### 8.1 主要风险

| 编号 | 风险 | 影响 | 缓解 |
|---|---|---|---|
| R1 | **安全错觉**：用户以为有沙箱，实际只是审批 | 高（数据/系统损坏） | 启动即打印安全等级；文档明示；审批 UI 显示“未隔离” |
| R2 | **框架升级破坏 API**（`interrupt()` / `stream_events` 语义变化） | 中 | 锁定版本；在 `TESTING.md` 建“框架契约测试” |
| R3 | **checkpoint 被误当审计** | 中（合规/复盘失败） | 明确双轨；事件日志为审计唯一来源 |
| R4 | **Windows 进程泄漏** | 高（后台进程继续改文件） | Job Object + “取消后进程表断言”测试 |
| R5 | **环境变量泄漏** | 高（密钥外泄） | 默认白名单式注入（allowlist），而非黑名单 |
| R6 | **自建工具层成本**（取代内置工具） | 中（工期） | 先只做 5 个工具；用协议抽象，便于后续接内置 |

### 8.2 替代方案（为什么没选）

| 方案 | 优点 | 为什么不选 |
|---|---|---|
| **纯 LangGraph 自建循环**（不用 DeepAgents） | 完全可控 | 需自建压缩、子 Agent、skills 等；首版收益低。**保留为退路**（见 E-2） |
| **把 Codex CLI 当子进程调用** | 立刻可用 | 无法控制权限模型；无法审计内部；产品差异化消失；且 Codex 是 Rust 二进制、Windows 沙箱能力未验证（`docs/07` §11） |
| **其他 Agent 框架** | 可能更轻 | 未评估；且用户已定引擎方向。**不作为当前选项** |
| **在 DeepAgents 内置工具之上加审计中间件** | 改动小 | 无法解决 `execute` 不受 `permissions` 约束的裂缝（D1.3）；审计与策略仍分裂 |

### 8.3 退出条件（何时放弃本决策）

| 编号 | 触发条件 | 动作 |
|---|---|---|
| **E-1** | A1 失败：DeepAgents 无法在目标 Python 版本安装/运行最小图 | 退回“纯 LangGraph”，重写 ADR 002 |
| **E-2** | A2 失败且 A3 也失败：既不能替换工具，也不能安全实现审批 | 退回“纯 LangGraph 自建循环” |
| **E-3** | 框架在 2 个迭代内出现 ≥2 次破坏性变更，且无可行 pin 策略 | 冻结升级，评估替换 |
| **E-4** | 性能不可接受（单轮编排开销 > 300ms，不含模型时间） | 评估去掉 DeepAgents 层 |
| **E-5** | 安全评审认定“审批-only”不满足上线要求，且 OS 隔离无法在 Windows 落地 | 暂停发布，改执行环境（WSL/容器） |

> E-5 特别说明：这是唯一可能导致**产品形态变化**的退出条件（从“Windows 本机”改为“隔离环境”）。

---

## 9. 决策后果

### 正面
- 不重复造“模型↔工具”编排轮子；把有限精力放在**安全、审计、可测试性**上。
- LangGraph 的 checkpoint 直接给了“崩溃可恢复”，不必自建会话恢复。

### 负面 / 需要承担的成本
- 自建 5 个工具 + 4 个服务，前期工作量高于“直接用内置工具”。
- 需要维护“框架契约测试”，防止升级破坏。
- 需要自己实现 Windows 进程管理（Job Object），这是最脏的一块。

### 对后续 ADR 的输入
- ADR 002（待写）：工具层协议与原子编辑策略
- ADR 003（待写）：Windows 进程管理与取消语义
- ADR 004（待写）：安全等级分档与 OS 隔离选型

---

## 10. 参考

- 研究文档：`E:\codex-research\docs\00`、`03`、`04`、`06`、`07`、`11`；`evidence/{source-index,test-results,open-questions}.md`
- Codex commit：`e344f4b6fc2ae01acc9ec0e3e0d797ffe0c00b85`
- LangGraph Persistence：https://docs.langchain.com/oss/python/langgraph/persistence.md
- LangGraph Interrupts：https://docs.langchain.com/oss/python/langgraph/interrupts.md
- Deep Agents overview：https://docs.langchain.com/oss/python/deepagents/overview.md

> 上述三个 URL 的内容为**文档级证据**（2026-10 抓取）。框架实际行为以安装后的验证为准（A1–A3）。
