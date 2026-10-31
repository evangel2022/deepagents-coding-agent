# ARCHITECTURE · 总体架构与模块边界

- 版本：v1.3（设计基线 + **已实现最小内核、生命周期持久化与代码修改闭环**，2026-10-28）
- 适用对象：实现者、评审者、后续 ADR 作者
- 关联：`README.md`、`adr/001-engine-choice.md`（引擎选型）、`adr/002-session-persistence.md`、
  `SECURITY.md`（安全策略）、`specs/agent-execution-loop.md`（执行闭环）、
  `specs/session-turn-lifecycle.md`、`specs/recovery-and-cancellation.md`、
  `specs/code-change-workflow.md`、`docs/CODE_CHANGE_WORKFLOW.md`、
  `specs/security-execution.md`、`docs/TUI.md`、`docs/MODEL_CONFIG.md`

---

## 0. 实现状态与有意偏离（2026-10-28）

**已实现**：CLI、Textual TUI、Session、Turn 生命周期、Session/Turn/Approval SQLite 持久化、
Agent Adapter、Tool Layer（6 工具，含 codebase 索引/检索/上下文）、Workspace、
Execution、Permission/Approval、Event Bus + JSONL 审计、LangGraph SQLite checkpoint
与显式恢复、代码修改/范围/Diff 审查/验证/有限修复工作流。测试 306 passed，覆盖率 85%。

与本文设计基线的差异：

| 项 | 设计 | 实际（v0.2.0） | 原因 |
|---|---|---|---|
| 审批位置 | 独立 guard 图节点 + `interrupt()` | Tool Layer 执行前同步调用 ApprovalService | 本版不使用 interrupt；副作用仍在审批后 |
| 检查点 / resume | LangGraph checkpoint + `resume` | **已实现** SQLite checkpoint + 显式 `dca resume`；`next=tools` 仅在有 pending/expired 审批证据时允许重入并重新审批 | 见 `adr/002`、`specs/recovery-and-cancellation.md` |
| 原子写 | 临时文件 + 备份 rename | 临时文件 + `os.replace` / hardlink create | `os.replace` 在同卷原子；失败保留原文件；无备份舞步 |
| 进程树 | Job Object | Job Object + `taskkill /T /F` 降级 | Windows 实测；仍为 best-effort |
| CLI → services | R6 禁止 | CLI 只调用 Session/Diagnostics | 保持 R6；`doctor` 通过 Diagnostics 服务 |
| 搜索工具 | 工具层之一 | `search` 三合一（list/glob/grep）+ `codebase` 受控检索 | 按规格实现 |
| 修改闭环 | 未明确 | `CodeChangeWorkflow` 编排 Session/Tool/验证；不新建 LangGraph 状态机 | 复用现有执行路径 |
| `read_file` 越界 | 设计中 `ASK` | **直接 DENY** | 任务要求“拒绝未授权访问”；更严格 |
| 审批 Diff 预览 | 审批时显示 Diff | 执行后显示完整 Diff；审批显示路径/模式/长度 | 首版简化；列为未实现 |
| 模型流式 | `stream_events` | `graph.stream(..., stream_mode=["messages","values"])` 用于 TUI 的 `assistant_delta`；非流式 provider 回退到完整消息。真实 provider token 流未验证 |

---

## 1. 目的与范围

### 1.1 目的

定义第一版（Windows CLI）的模块划分、职责边界、依赖方向与失败处理，
使实现者可以在**不重新讨论架构**的前提下并行开发，并让评审者能核对“代码是否越界”。

### 1.2 范围内

- 单 Agent、单会话、串行工具执行的 CLI 产品
- 工作区读写、命令执行、测试运行、结果汇报
- 权限决策、审批、审计
- 取消语义

### 1.3 范围外（第一版不做）

- 多 Agent 并发 / 子 Agent
- 云端执行、远程工作区
- 长期记忆、跨会话知识库
- 桌面 UI
- 硬沙箱（OS 级隔离）——见 §9 与 `SECURITY.md` §4

---

**适用范围**：本产品的模块划分、职责边界、依赖方向与失败处理；供实现者与评审者使用。
**不适用**：具体工具的参数定义（见 `specs/workspace-and-tools.md`）、安全策略细则（见 `SECURITY.md`）。

---
## 2. 系统上下文

```
┌──────────────┐      stdin/stdout（流式）      ┌───────────────────────────┐
│   用户/终端   │ ◄────────────────────────────► │  CLI (本产品)              │
└──────────────┘                                └────────────┬──────────────┘
                                                             │ 进程内调用
                                                             ▼
                                                ┌───────────────────────────┐
                                                │ Task/Session Manager      │
                                                └────────────┬──────────────┘
                                                             ▼
                                                ┌───────────────────────────┐
                                                │ Agent Adapter             │
                                                │ (DeepAgents + LangGraph)   │
                                                └───────┬───────────┬───────┘
                                                        │           │
                                      工具调用（进程内）  │           │ 状态
                                                        ▼           ▼
                                    ┌──────────────────────┐  ┌──────────────┐
                                    │ Tool Layer (6 工具)   │  │ Persistence  │
                                    └───┬───────┬──────┬───┘  └──────────────┘
                                        │       │      │
                         ┌──────────────┘       │      └──────────────┐
                         ▼                      ▼                     ▼
              ┌────────────────────┐  ┌──────────────────┐  ┌──────────────────┐
              │ Permission Service │  │ Workspace Service│  │ Execution Service│
              └────────────────────┘  └──────────────────┘  └──────────────────┘
                         │                      │                     │
                         └──────────────────────┴─────────────────────┘
                                                ▼
                                   ┌──────────────────────────┐
                                   │ OS（Windows 文件系统/进程）│
                                   └──────────────────────────┘

              Event System：贯穿所有模块，单向广播 → CLI 渲染 + 审计落盘
```

**关键约束**：权限判定发生在 **Tool Layer**，不是发生在 prompt 或 Agent Adapter。
理由是研究结论 E7/E11：Codex 的“工具入口不统一”导致审批与沙箱容易分裂；
我们要把判定收敛到**唯一入口**。

---

## 3. 模块边界（9 个候选模块）

> 每个模块给出：职责 / 不负责什么 / 接口边界 / 依赖方向 / 失败处理。
> 接口签名均为〔计划〕，实现时可微调，但**边界与依赖方向不得反转**。

### 3.1 CLI

| 项 | 内容 |
|---|---|
| **职责** | 解析参数；读取用户任务；渲染事件流；呈现 Diff；弹出审批；接收 Ctrl-C；退出码 |
| **不负责** | 不直接调用工具、不读写工作区、不做权限判定 |
| **接口边界** | 上游：`TaskSessionManager`（提交任务、订阅事件、回传审批决定、请求取消） |
| **依赖方向** | CLI → Session（单向）；**禁止** CLI → Workspace/Execution |
| **失败处理** | 渲染异常降级为纯文本；事件流断开时提示“任务仍在运行，可用 `--resume <id>` 恢复”（〔计划〕）；未知异常打印 traceback 摘要 + 退出码 1 |

已实现命令形态：

```
dca run "<task text>"                    # 创建 Session/Turn，持久化执行
dca run --task-file task.md              # 从文件读任务
dca run ... --request-id ID              # 幂等请求 ID
dca session list [--cwd DIR]             # 列出 Session
dca session show SESSION_ID [--cwd DIR]  # 查询 Turn/Approval/checkpoint
dca session recover SESSION_ID           # active -> interrupted，不自动运行
dca resume TURN_ID [--cwd DIR]           # 仅 interrupted + checkpoint
dca cancel TURN_ID [--cwd DIR]           # 记录跨进程取消请求
dca doctor                               # 自检环境
```

> `dca resume` 需要显式 `session recover` 产生 `interrupted`；终态 Turn 不能重新运行。
> 跨进程 `cancel` 是轮询标记，不是即时 SIGKILL，也不撤销已完成的副作用。

### 3.2 Task/Session Manager

| 项 | 内容 |
|---|---|
| **职责** | 生命周期拥有者：创建 session、绑定 `thread_id`、驱动图执行、维护状态机、处理取消、决定何时落 checkpoint、何时写终止事件 |
| **不负责** | 不实现工具、不决定权限、不渲染 UI |
| **接口边界** | 上游：CLI；下游：`AgentAdapter`、`Persistence`、`EventSystem` |
| **依赖方向** | Session → AgentAdapter；Session → Persistence；Session → EventSystem（发布） |
| **失败处理** | 引擎异常 ⇒ 发 `session.failed`/`turn.failed` 事件 + 保留 checkpoint；取消 ⇒ 发 `session.cancelled`/`turn.cancelled`；状态库不可用 ⇒ **不**把持久化失败说成成功，CLI 返回失败；事件记录失败 ⇒ `audit.degraded` |

**状态所有权**：Session 是**唯一**拥有“任务是否结束”判断权的模块。
Agent Adapter 只报告“图是否到达 END”，Session 负责映射为用户可见终态。

### 3.3 Agent Adapter

| 项 | 内容 |
|---|---|
| **职责** | 封装 DeepAgents 调用：构建图、注入系统提示、注册工具、驱动 `stream_events`、把框架事件翻译成内部事件、把取消信号转成图取消 |
| **不负责** | **不做权限判定**；不做文件/进程操作；不决定重试策略 |
| **接口边界** | 上游：Session；下游：Tool Layer（注册）、EventSystem（翻译后的事件） |
| **依赖方向** | Adapter → Tool Layer（仅注册与调用）；Adapter → EventSystem |
| **失败处理** | 框架异常 ⇒ 包装为 `AgentError`（含原始栈）；工具异常 ⇒ 由工具层返回结构化错误（**不抛到框架外**）；超长上下文 ⇒ 依赖框架压缩并记录 `context.compacted` 事件 |

**关键设计**（对应 `adr/001` D1.2、`adr/002`）：
审批仍在 Tool Layer 内同步执行（`PermissionService.evaluate`）。
**v0.2 已实现** LangGraph `SqliteSaver` checkpoint：
- `AgentAdapter` 接受 `checkpointer` 与 `thread_id`；
- 新 Turn 用 `invoke(input, config)`，恢复 Turn 用 `invoke(None, config)`；
- 图停在 `tools` 节点时，只有 pending/expired 审批能证明副作用尚未开始时才允许重入；
  重入后仍重新走当前权限和审批；没有该证据则拒绝，避免不确定的工具副作用重放；
- checkpoint 与事件日志分离，checkpoint 不被当作审计。

### 3.4 Workspace Service

| 项 | 内容 |
|---|---|
| **职责** | 路径解析与规范化；读文件；列目录；写文件（**原子**）；应用补丁；生成 Diff；受保护路径识别 |
| **不负责** | 不做权限“决定”（只做判定查询）；不执行命令 |
| **接口边界** | 上游：Tool Layer、CLI（只读 Diff 渲染）；下游：文件系统 |
| **依赖方向** | Workspace → Permission（**查询**“我能不能写这个路径”）；Workspace → 文件系统 |
| **失败处理** | 路径越界 ⇒ `PathDeniedError`（**不重试**）；文件不存在 ⇒ `NotFoundError`；写失败 ⇒ 回滚已写入部分（见 §5 原子写）；编码错误 ⇒ `DecodeError` 并附字节偏移 |

〔计划〕核心接口：

```python
class WorkspaceService(Protocol):
    def resolve(self, path: str) -> ResolvedPath: ...          # 规范化 + 越界判定
    def read_text(self, path: str, *, max_bytes: int) -> ReadResult: ...
    def list_dir(self, path: str, *, max_entries: int) -> list[DirEntry]: ...
    def write_text(self, path: str, content: str, *, expected_sha256: str | None) -> WriteResult: ...
    def apply_patch(self, patch: str) -> PatchResult: ...      # 原子或可回滚
    def diff(self, paths: list[str]) -> str: ...               # 统一 diff 文本
```

### 3.5 Execution Service

| 项 | 内容 |
|---|---|
| **职责** | 启动子进程；设置 cwd/环境（**白名单**）；捕获 stdout/stderr；超时；取消；进程树终止；输出截断；退出码 |
| **不负责** | 不决定“能不能跑”（那是 Permission）；不构造 shell 命令字符串（那是工具契约） |
| **接口边界** | 上游：Tool Layer；下游：OS 进程（Windows Job Object / Unix 进程组） |
| **依赖方向** | Execution → Permission（**查询**）；Execution → OS |
| **失败处理** | 超时 ⇒ 杀树 + `exit_code=124` 语义；取消 ⇒ 杀树 + `cancelled=true`；spawn 失败 ⇒ `SpawnError`（含 Win32 错误码）；输出超限 ⇒ 截断并标记 `truncated=true` |

〔计划〕核心接口：

```python
class ExecutionService(Protocol):
    async def run(self, spec: CommandSpec, ctx: ExecContext) -> ExecResult: ...
    async def cancel(self, run_id: str) -> CancelResult: ...
```

### 3.6 Permission Service

| 项 | 内容 |
|---|---|
| **职责** | 策略求值：对“某个工具调用 + 参数”给出 `Allow / Deny / Ask`；审批流编排；规则匹配；把结果与 `tool_call_id` 绑定 |
| **不负责** | 不做 IO、不杀进程、不渲染 UI |
| **接口边界** | 上游：Tool Layer（每次调用前）；下游：CLI（审批 UI）、Persistence（审计） |
| **依赖方向** | Tool Layer → Permission；Permission → CLI（仅审批通道）；Permission **不依赖** Workspace/Execution |
| **失败处理** | 策略文件损坏 ⇒ **fail-closed**（拒绝并报错，不静默放行）；审批超时/通道断开 ⇒ `Abort`；未知工具 ⇒ `Deny` |

**关键**：Permission 是**纯函数式判定 + 审批通道**，不持有工作区句柄——避免“判定时看到的状态”与“执行时看到的状态”不一致。

### 3.7 Event System

| 项 | 内容 |
|---|---|
| **职责** | 定义事件类型；发布/订阅；保证顺序（单会话内单调递增 `seq`）；把事件分发给 CLI 渲染器与审计记录器 |
| **不负责** | 不持久化（由 Persistence 负责）；不做业务判断 |
| **接口边界** | 生产者：Session/Adapter/Tools/Services；消费者：CLI、Recorder |
| **依赖方向** | 所有模块 → EventSystem（单向发布）；**EventSystem 不反向调用任何模块** |
| **失败处理** | 订阅者抛异常 ⇒ 隔离该订阅者（记录并移除），不影响主流程；审计写入失败 ⇒ 发 `audit.degraded` 事件并继续（但标记会话不可审计） |

**事件是最重要的可观测性资产**：`ARCHITECTURE` 要求“每个用户可见状态变化都有对应事件”，
否则 CLI 无法正确渲染、审计无法回放。

### 3.8 Persistence

| 项 | 内容 |
|---|---|
| **职责** | 三轨持久化：① SQLite Session/Turn/Approval 状态（`state.db`）② LangGraph SQLite checkpoint（`checkpoints.sqlite`）③ 追加式 JSONL 事件日志（审计）；会话元数据与恢复租约 |
| **不负责** | 不做业务判断、不做压缩、不做权限、不重启 OS 子进程 |
| **接口边界** | 上游：Session（checkpoint/状态）、Recorder（事件日志） |
| **依赖方向** | Session → Persistence；Recorder → Persistence（单向，彼此不感知） |
| **失败处理** | checkpoint 写失败 ⇒ 记录失败/不可恢复；事件日志写失败 ⇒ `audit.degraded`；状态库不可用 ⇒ CLI 失败，不伪造成功 |

**禁止**：不得把 checkpoint 当审计日志用（`adr/001` D1.4、`docs/04` 附录 A·R1）。
两者语义不同：checkpoint 是**状态快照**，事件日志是**发生过什么**。

### 3.9 Evaluation

| 项 | 内容 |
|---|---|
| **职责** | 单元/集成/端到端测试的资产与门禁；fake model；回归场景库；质量指标（如“越界尝试必须被拒”） |
| **不负责** | 不参与运行时 |
| **接口边界** | 读取：所有模块的公共接口；产出：测试报告（**真实执行结果**） |
| **依赖方向** | Evaluation → 所有模块（只读/驱动），不被任何模块依赖 |
| **失败处理** | 测试环境缺依赖 ⇒ 明确 skip 并记录原因（**不得**记为 pass） |

### 3.10 Codebase Understanding（Tool Layer 子模块）

| 项 | 内容 |
|---|---|
| **职责** | 受控目录地图、文件名/文本/正则检索、文本符号/调用点、上下文组装与预算 |
| **不负责** | 不做权限决定、不执行命令、不声称完整 AST/调用图、不使用向量库 |
| **接口边界** | 仅由 `codebase` 工具调用；输入 `WorkspaceService`；输出携带 path/line/source |
| **依赖方向** | `codebase` → Workspace（只读）；不反向依赖 Session/Event/CLI |
| **失败处理** | 单文件不可读记录 issue 后继续；超限/截断明确标记；stale 明确标记 |

代码：`src/dca/tools/codebase/`。规格见 `specs/codebase-indexing.md`、
`specs/code-search.md`、`specs/context-builder.md`。

### 3.11 Code Change Workflow（Session 之上的编排层）

| 项 | 内容 |
|---|---|
| **职责** | 只读计划、基线/范围/脏文件保护、Diff 审查、真实验证、有限修复、结构化报告 |
| **不负责** | 不替代 Tool Permission；不实现第二套 LangGraph；不自动 stash/reset/commit；不执行未批准高风险修复 |
| **接口边界** | 上游 CLI；调用 TaskSessionManager/AgentRunner、WorkspaceService、ExecutionService、CodebaseService |
| **依赖方向** | CLI → Workflow → Session；Workflow → Workspace/Execution/Codebase 仅只读/验证用途 |
| **失败处理** | 没有验证/没有变更/范围异常/审查阻断/agent 失败均 `passed=false`；报告保留未执行项 |

代码：`src/dca/workflow/`；写入守卫协议：`src/dca/tools/scope.py`。
规格：`specs/code-change-workflow.md`、`docs/CODE_CHANGE_WORKFLOW.md`。

### 3.12 Textual TUI（CLI 层）

| 项 | 内容 |
|---|---|
| **职责** | 聊天记录、多行输入、真实阶段状态、审批 Modal、Diff 查看、斜杠命令 |
| **不负责** | 不复制规划/工具/权限/验证逻辑；不在 UI 事件循环里阻塞模型调用 |
| **接口边界** | TUI → `TuiController` → `CodeChangeWorkflow` → Session/Tool Layer |
| **线程** | 模型/工作流在 worker thread；事件通过 `call_from_thread` 回到 UI |
| **审批** | `TuiApprovalHandler` 把同步 `ApprovalHandler.decide` 桥接到 Textual Modal |
| **取消** | 从真实 `session.started` 取 turn_id，调用 `SessionService.request_cancel` |
| **失败** | 真实异常显示到聊天；busy 时 `/quit` 拒绝退出；关闭时取消待审批 |

代码：`src/dca/tui/`；用户文档：`docs/TUI.md`。

### 3.13 Model Config（CLI/TUI 配置层）

| 项 | 内容 |
|---|---|
| **职责** | profile 持久化、Windows Credential Manager key、模型参数校验、模型实例创建、连接测试 |
| **不负责** | 不执行工具、不写工作区、不把 key 写入普通配置或日志 |
| **配置** | TUI：`<workspace>\.dca\model-config.json`；库级默认 `%APPDATA%\dca\config.json` |
| **Provider** | `openai`、`openai-compatible`、`deepseek`（OpenAI-compatible Chat Completions） |
| **凭据** | `advapi32.CredWriteW/CredReadW`，没有明文回退；无 credential_ref 时可用 provider env |
| **优先级** | 显式 `--model` > 持久化 active profile > `DCA_MODEL` > 未配置 |
| **切换** | 保存成功且 `build_chat_model` 成功后才切换；旧模型保留在失败路径 |
| **菜单** | `ModelMenuScreen` 只展示非秘密 profile；Enter 切换到真实模型实例，Esc 取消 |
| **失败** | 配置损坏/凭据缺失/后端不可用/参数不支持均显式报错 |

代码：`src/dca/model_config.py`、`src/dca/tui/settings.py`、`src/dca/tui/model_menu.py`；
文档：`docs/MODEL_CONFIG.md`、`docs/TUI.md`。

### 3.14 Workspace State（TUI 工作区边界）

| 项 | 内容 |
|---|---|
| **职责** | 候选路径校验、读写探针、切换、最近列表/默认工作区持久化 |
| **不负责** | 不执行工具、不移动/删除项目文件、不替代 OS 沙箱 |
| **当前根** | `TuiController.workspace` / `TuiController.lifecycle` 在切换时一起替换 |
| **持久化** | `<workspace>\.dca\workspaces.json`，原子写；成功后镜像到新工作区 |
| **Session** | `SessionService` 保存每个 Session 的 `workspace_root`；恢复使用记录值 |
| **失败** | 校验/探针/持久化失败保留旧工作区；活动任务期间拒绝切换 |
| **Shell** | cwd 绑定新根；仍不是 OS 隔离，已批准子进程可越界 |

代码：`src/dca/workspace_state.py`、`src/dca/tui/workspace_menu.py`；
文档：`docs/WORKSPACE.md`。

### 3.15 Multi-Agent Scheduling（受控协作）

| 项 | 内容 |
|---|---|
| **职责** | 子任务模型、依赖/并发调度、角色工具白名单、结果证据验收 |
| **主 Agent** | `MultiAgentCoordinator`；当前使用确定性的最小分解，不伪造模型规划 |
| **子 Agent** | `SessionSubTaskExecutor` 用真实 `TaskSessionManager`/`AgentAdapter` 执行 |
| **隔离** | Research/Review/Test 只读；Coding 受 `ChangeSetManager.write_paths` 限制 |
| **并行** | 只读任务有界并行；共享工作区写任务强制串行 |
| **失败** | 依赖失败阻断后继；有限重试；鉴权/权限/参数错误不重试 |
| **取消** | Scheduler cancel → CancelToken；底层线程中断为 best-effort |
| **证据** | Coding 必须有实际 files_changed；Test 必须有 tests_run；否则不 accepted |
| **DeepAgents** | 当前未启用原生 `task` 工具；因 AgentAdapter 禁用 general-purpose subagent 且需保持审批/scope |

代码：`src/dca/multiagent/`、`src/dca/tui/controller.py`、`src/dca/tui/app.py`；
文档：`docs/MULTI_AGENT.md`。

### 3.16 Task State Store（Phase A）

| 项 | 内容 |
|---|---|
| **职责** | TaskPlan/SubTask/TaskEvent 状态机、SQLite 事务、重启恢复摘要 |
| **数据库** | `<workspace>\.dca\multiagent.db`；独立于 Session `state.db` |
| **状态机** | `TaskStateMachine`；非法转换拒绝；safe_recovery/retry 显式标志 |
| **事务** | `BEGIN IMMEDIATE`；状态更新与事件同一事务 |
| **恢复** | running 只读→interrupted；running 写→needs_review；终态保留 |
| **不负责** | 不重新执行写任务、不自动切换工作区、不合并 Git worktree |
| **TUI** | 启动恢复摘要；`/tasks` 从 SQLite 读取；`/team` 创建 TaskPlan |

代码：`src/dca/multiagent/state.py`、`src/dca/multiagent/store.py`；
文档：`docs/TASK_STATE.md`。

### 3.17 AgentRegistry 与 ResourceManager（Task 015-C）

| 项 | 内容 |
|---|---|
| **AgentRegistry** | `AgentProfile`；角色/能力/工具/read_only/enabled/timeout 配置 |
| **权限链** | Profile.allowed_tools → SessionConfig → ToolContext → build_tools；不绕过 ChangeSetManager |
| **ResourceManager** | 全局/只读/写/每 Agent 并发；工作区写锁；Lease 释放幂等 |
| **等待** | timeout + CancelToken；等待取消不启动 Agent |
| **并发分层** | Scheduler 保留依赖/worker 池；ResourceManager 负责运行期策略与 workspace 锁 |
| **异常** | Lease 上下文管理器释放；持久化失败不发布 succeeded |
| **限制** | 共享工作区、无 Git Worktree、无硬线程终止 |

代码：`src/dca/multiagent/registry.py`、`src/dca/multiagent/resources.py`、
`src/dca/multiagent/executor.py`；
文档：`docs/TASK015C_ARCHITECTURE.md`。

### 3.18 TaskMonitor 与资源可观测性（Task 015-D）

| 项 | 内容 |
|---|---|
| **入口** | `/monitor`；`TaskMonitorScreen` |
| **任务数据** | TaskPlan/SubTask/TaskEvent 从 TaskStore 读取 |
| **Agent** | AgentRegistry.available；running 任务由 SubTask 派生 |
| **资源** | ResourceManager.snapshot；资源事件持久化到 TaskEvent |
| **事件** | task_ready/started/succeeded/failed/cancelled/interrupted/needs_review；resource_waiting/acquired/released |
| **刷新** | Refresh 按钮或 `r`；无实时推送 |
| **并发** | 保留 Scheduler + ResourceManager 双层限制；ADR 003 |

代码：`src/dca/tui/task_monitor.py`、`src/dca/multiagent/resources.py`；
文档：`docs/TASK015D_ARCHITECTURE.md`。

### 3.19 Git Worktree 隔离（Task 015-E）

| 项 | 内容 |
|---|---|
| **WorktreeManager** | 每个 Coding 写任务使用 `.dca/worktrees/<task_id>` 和 `dca/task/<task_id>` |
| **Git 安全** | argv、固定 cwd、timeout、stdout/stderr/退出码、路径/分支校验 |
| **基线** | 必须为明确 commit；默认要求主工作区 clean；`cat-file` 检查必需路径 |
| **TaskStore** | schema v3，独立 `task_worktrees` 表，task_id UNIQUE |
| **Executor** | Worktree 作为 WorkspaceService/SessionConfig/ChangeSetManager 根 |
| **只读 Agent** | Research/Test/Review 继续使用主工作区只读 |
| **清理** | 仅人工 confirm；active/dirty/untracked 拒绝；不自动删除 |
| **不负责** | 自动 Diff 合并、ReviewManager |

代码：`src/dca/multiagent/worktree.py`、`src/dca/multiagent/executor.py`；
文档：`docs/TASK015E_ARCHITECTURE.md`。

---

## 4. 依赖方向（唯一的合法图）

```
CLI ──────────► Workflow ──────────► Session ──────────► AgentAdapter ──────────► ToolLayer
                    │                      │                     │
                    │                      │        ┌────────────┼─────────────┐
                    ▼                      ▼        ▼            ▼             ▼
               Codebase/Verify       Persistence  EventSystem  Permission  Workspace/Execution
                   ▲                      ▲           │            │           │
                   │                      │           │            ▼           ▼
              (Recorder) ────────────────┘           │          FS/OS       OS 进程
                                                     └──► CLI（审批通道）
```

**硬规则**（评审时逐条检查）：

| # | 规则 | 违反示例 |
|---|---|---|
| R1 | 只有 Tool Layer 可以调用 Workspace/Execution | AgentAdapter 直接 `open()` 文件 ❌ |
| R2 | 只有 Permission Service 可以做 allow/deny/ask 决定 | Tool 内部写死 `if path.endswith('.env'): deny` ❌ |
| R3 | Workspace/Execution 只能**查询** Permission，不能修改策略 | Workspace 自动“临时放行” ❌ |
| R4 | EventSystem 不被任何模块依赖（只能被发布） | EventSystem 调 Session 取状态 ❌ |
| R5 | Persistence 不反向调用业务模块 | Persistence 触发“保存后发事件” ❌（应由 Session 发） |
| R6 | CLI 不直接接触 Workspace/Execution | CLI 自己跑 `git diff` ❌ |

**R1 说明（代码修改工作流）**：`workflow` 是 Session 之上的编排层，只做**只读**
规划/基线/Diff 收集；它通过 `WorkspaceService` 读取路径/哈希，通过
`dca.tools.process` 的 Tool Layer 桥执行显式验证命令。真正的写入仍然只能经过
`edit_file` Tool → Permission → Workspace。Workflow 不直接写文件、不直接调用
`ExecutionService`（由 `tests/architecture/test_imports.py` 检查）。

---

## 5. 关键横切设计

### 5.1 原子写入（对应研究 E9）

〔决策〕设计流程（临时文件 + 备份 rename）在本版被简化：

```
1) resolve + Permission 判定
2) 在目标同目录写 <target>.dca-tmp-<rand>
3) flush + fsync
4) create: hardlink 临时文件到目标（已存在则失败）；overwrite/replace: os.replace
5) 失败：删除临时文件，原文件保持不变
```

- `os.replace` 在同卷上是原子替换；Windows 上目标存在时也可用。
- `create` 优先 `os.link`，避免覆盖已存在文件；不支持 hardlink 时回退 `os.rename`。
- **不再使用** `<target>.dca-bak-*` 备份舞步；`os.replace` 失败不会先删除原文件。
- 已知限制：路径检查与打开之间存在 TOCTOU 窗口；MVP 不做 OS 级锁定。

### 5.2 进程树终止（对应研究 E14）

〔决策〕Windows 实现：

```
CreateJobObject + SetInformationJobObject(JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
→ spawn 子进程 → OpenProcess + AssignProcessToJobObject
→ 取消/超时时 TerminateJobObject（整组）
```

- 实现位置：`src/dca/services/execution.py`；Job 绑定失败时降级为
  `taskkill /PID <pid> /T /F`，并标记 `tree_kill_degraded`。
- 已实测：超时/取消后子进程停止写心跳文件；孙进程覆盖仍未单独断言。
- 〔待验证〕A4 的极端失败模式、Job 嵌套与孙进程回收率。

### 5.3 事件信封（所有事件统一结构）

〔计划〕：

```json
{
  "seq": 42,
  "ts": "2026-10-28T00:00:00.000Z",
  "session_id": "s-...",
  "type": "tool.exec.finished",
  "payload": { "...": "..." }
}
```

规则：`seq` 单会话单调递增；`type` 为稳定枚举；`payload` 可扩展但**不得**包含明文密钥。

### 5.4 错误模型（跨模块统一）

〔计划〕三层：

| 层 | 类型 | 是否可重试 | 用户可见 |
|---|---|---|---|
| 用法/输入错误 | `UsageError` | 否 | 是（简洁提示） |
| 策略拒绝 | `PolicyDenied` | 否（除非用户改策略） | 是（含原因 + 建议） |
| 执行失败 | `ExecutionError` | 视情况（网络抖动的模型调用可重试；工具不自动重试） | 是（含诊断信息） |
| 内部缺陷 | `InternalError` | 否 | 部分（含 trace id） |

> 与研究结论一致：Codex **不自动重试工具**（`docs/03` §8），只重试模型请求。
> 我们也采用同样策略：模型层可重试，工具层不重试（除非显式配置且工具幂等）。

---

## 6. MVP 数据流（一次完整闭环）

对应 `specs/agent-execution-loop.md` 的 7 步：

```
1. CLI: 读任务文本 → session.submit(task)
2. Session: 建 session_id + thread_id → 创建图执行 → 发 session.started
3. Adapter: 模型第 1 轮 → 产出"读文件"意图（工具调用）
4. ToolLayer.read_file → Permission(Allow) → Workspace.read_text → 事件 tool.read.finished
5. Adapter: 模型基于内容 → 产出修改方案（文本）+ 编辑工具调用
6. ToolLayer.edit → Permission(Ask→用户批准) → Workspace.write(原子) → 事件 tool.edit.finished
7. CLI: 渲染 Diff
8. ToolLayer.run_tests → Permission(Ask) → Execution.run(超时/取消/杀树) → 事件 test.finished
9. Adapter: 模型总结 → 图到 END → Session 发 session.completed
```

每一步都产生事件；**任何一步失败都必须产生对应 `*.failed` 事件**，不允许静默。

---

## 7. 状态所有权（谁拥有什么）

| 状态 | 拥有者 | 副本策略 | 变更通知 |
|---|---|---|---|
| 会话是否结束 | Session | 无副本 | `session.*` 事件 |
| 图状态 / messages | LangGraph（checkpoint） | Session 只读快照 | `graph.state` 事件（摘要） |
| 工具调用记录 | Tool Layer | 事件日志 | `tool.*` 事件 |
| 审批决定 | Permission | 审计（与 `tool_call_id` 绑定） | `approval.*` 事件 |
| 工作区文件内容 | 文件系统 | 无副本（**不缓存**） | `tool.edit.finished` + Diff |
| 进程状态 | Execution | 内存 + 事件 | `tool.exec.*` 事件 |

**反模式**：在工作区内做“内容缓存”以加速——会导致 Diff 与实际不一致，禁止。

---

## 8. 扩展点（为后续里程碑预留，不实现）

| 扩展点 | 预留方式 | 何时做 |
|---|---|---|
| 多 Agent | `AgentAdapter` 接口允许多实例；`session_id` 已是多会话键 | 不在 v1 |
| 硬沙箱 | `Execution` 的 `CommandSpec` 预留 `sandbox_profile` 字段 | ADR 004 |
| 远程执行 | `ExecutionService` 是接口，可换实现 | 不在 v1 |
| 更多工具 | `ToolLayer` 用注册表，新增工具不改核心 | 按需 |
| 桌面 UI | 事件流已是唯一渲染输入 | 不在 v1 |

---

## 9. 与 Codex 的架构映射（供对照）

| Codex 概念（〔证据〕） | 我们的对应（〔决策〕） | 差异说明 |
|---|---|---|
| `Session`（大对象，状态+调度+事件+持久化） | Session + Persistence + EventSystem 三者拆分 | 避免巨型对象 |
| `RegularTask` / `run_turn` / Step 三层循环 | LangGraph 条件边（单层图循环） | 层级更浅，依赖状态机正确性 |
| `ToolRouter` / `ToolRegistry` | Tool Layer 注册表 | 保留“注册表 + spec 投影”的思想 |
| `ToolOrchestrator` | Permission + Execution 的编排（**统一入口**） | 修正 Codex 的入口不统一（E7） |
| `RolloutItem` 事件流 | JSONL 事件日志 | 语义对齐 |
| `TurnComplete/TurnAborted` | `session.completed` / `session.cancelled` / `session.failed` | 增加 `failed` 以区分 |
| Windows 无沙箱 + 强制审批（E11） | 同档起步，但**显式标注安全等级** | 不制造安全错觉 |

---

## 10. 未决问题（架构层）

| 编号 | 问题 | 影响 | 当前决定 |
|---|---|---|---|
| AQ1 | 工具层用“多个独立工具”还是“1 个 `apply_patch` + 1 个 `run`” | 影响模型选择与提示词 | **已定：6 个工具**；任务 007 增加 `codebase`（map/search/file/tests/context/symbols）；`apply_patch` 未实现 |
| AQ2 | 是否保留 DeepAgents 内置文件工具 | 若保留，需额外审计中间件 | **不保留**；替换 FilesystemMiddleware + 工具节点校验 |
| AQ3 | checkpoint 存储介质（SQLite vs 文件） | 影响 resume 可靠性 | **已定：LangGraph `SqliteSaver`**，每个 Session 一个 `checkpoints.sqlite` |
| AQ4 | 是否需要“会话锁”防同一 thread_id 并发 | 多进程 CLI 场景 | **已实现 Turn 租约**；不做分布式 exactly-once |
| AQ5 | Diff 生成方式（内存 diff vs `git diff`） | 影响“非 git 工作区”支持 | **已定：内存 `difflib`**；审计只存摘要 |
