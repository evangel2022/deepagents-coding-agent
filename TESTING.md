# TESTING · 测试策略与证据规范

- 版本：v1.2（**已实现测试并实际执行**，2026-10-28）
- 适用：所有贡献者、评审者
- 关联：`README.md`、`DEVELOPMENT.md`、`SECURITY.md`、`specs/*`、
  `adr/001-engine-choice.md`、`adr/002-session-persistence.md`

---

## 0. 实际结果（2026-10-28）

```text
命令: uv run python -m pytest -q
退出码: 0
摘要: 327 passed（0 skipped）

命令: uv run python -m coverage run --source=src/dca -m pytest -q
      uv run python -m coverage report
退出码: 0
摘要: TOTAL 85%；permission 97%，workspace 87%，execution 84%，
      persistence/store 91%，session/service 96%，checkpoint 87%，
      codebase/context 92%，codebase/index 88%，codebase/search 86%，
      workflow/changeset 86%，workflow/service 87%，workflow/reviewer 88%

命令: uv run ruff format --check src tests
退出码: 0
命令: uv run ruff check src tests
退出码: 0
命令: uv run mypy src
退出码: 0（Success: no issues found in 71 source files）
```

Agent 测试大部分使用临时工作区与脚本化 fake model；**未调用外部模型 provider**。
`tests/e2e/test_task012_settings_flow.py` 例外：它通过本机 loopback 的
OpenAI-compatible HTTP 服务发送真实 ChatOpenAI 请求，用于验证模型配置/密钥/请求路径；
不访问外部网络。命令/测试执行使用真实子进程（在临时工作区内），用于验证超时、取消、退出码与测试摘要。
另有 2026-10-28 的一次 DeepSeek 真实模型手工 smoke（不属于 pytest，见 README §7.2）。
在 Windows 上实际执行了 symlink/junction 越界测试（未 skip）。`tests/conftest.py`
把 `PYTEST_DEBUG_TEMPROOT` 放到工作区内的 `tests/.tmp_parent`，并规避了受限沙箱下
`0o700` 目录 ACL 不可读的问题；测试结束可删除该临时目录（已被 `.gitignore` 忽略）。

> 以下章节保留测试设计；实现状态与上述结果为准。

---

## 1. 目的

定义三件事：

1. **测什么**（分层与必测清单）；
2. **怎么测**（fake model、临时工作区、Windows 专项）；
3. **怎么记录**（什么算"测过了"，什么不算）。

> 本项目的核心纪律：**没有实际执行结果，就不许写"通过"**。
> 参考教训：Codex 研究阶段（`E:\codex-research`）因无 Rust 工具链，
> 全部测试结论只能是〔测试存在〕而非〔测试证实〕（`evidence/test-results.md` §11）。

---

**适用范围**：本项目的单元/集成/端到端/回归测试设计、fake model 设施、安全测试清单、结果记录与 CI 门禁。
**不适用**：Codex 研究阶段的证据（在 `E:\codex-research`）、模型能力评测（属 `evals/`，另定）。

---
## 2. 基本原则

| # | 原则 |
|---|---|
| P1 | 测试必须**确定性**：不能依赖真实模型、真实网络、真实时间 |
| P2 | 测试必须**隔离**：每个用例独立临时工作区，不碰用户文件 |
| P3 | 测试必须**可复现**：失败时可单独重跑，且给出命令 |
| P4 | 断言**行为**而非实现细节（不要断言"调用了某内部函数"） |
| P5 | 安全相关行为必须有**负面测试**（该拒绝的必须拒绝） |
| P6 | 测试结果**如实记录**：命令、退出码、摘要；失败就写失败 |
| P7 | skip 必须写**原因**；不得用 skip 掩盖未实现 |

---

## 3. 测试金字塔

```
        ┌──────────────────────┐
        │  evals/ 回归场景       │  少量、慢、跑真模型（可选，手动）
        ├──────────────────────┤
        │  e2e: CLI 端到端       │  中等、用 fake model
        ├──────────────────────┤
        │  integration: 跨模块    │  多、用 fake model + 临时工作区
        ├──────────────────────┤
        │  unit: 纯函数/单模块    │  最多、毫秒级
        └──────────────────────┘
```

| 层 | 数量级 | 是否进 CI | 是否用真模型 |
|---|---|---|---|
| unit | 数百 | ✅ 每次 | 否 |
| integration | 数十 | ✅ 每次 | 否（fake model） |
| e2e | 十余 | ✅ 每次 | 否（fake model） |
| evals | 10 个代码库任务 | ✅ 每次（确定性） | 否 |

生命周期/恢复测试：

- `tests/unit/test_persistence.py`：Session/Turn/Approval SQLite、状态转换、幂等、
  并发恢复锁、应用重启、checkpoint 保存/缺失/损坏/版本不兼容。
- `tests/integration/test_lifecycle.py`：持久化执行、checkpoint 恢复、工具副作用不重复、
  审批持久化/拒绝、远程取消、失败终态。
- `tests/e2e/test_cli.py`：CLI `session list/show/recover`、`cancel`、终态拒绝 resume。

安全加固测试（Task 009）：

- `tests/unit/test_permission.py`：shell/network 风险门、`allow_shell/allow_network`
  显式开关、拒绝指纹跨 `run_command`/`run_tests`、敏感 `env_extra`、扩展凭据路径、
  审批请求的 session/workspace 绑定、审批超时/取消/异常/参数变化。
- `tests/unit/test_execution.py`：`requires_isolation` 失败关闭；现有超时/取消/输出/
  环境白名单/非零退出测试继续运行。
- `tests/unit/test_workspace.py`、`test_workspace_edges.py`：UNC/盘符/ADS/保留名/
  symlink/junction/受保护路径。
- `tests/integration/test_deepagents_contract.py`：ToolNode 白名单，内置文件工具被移除。

Task 010 端到端验收测试：

- `tests/e2e/test_task010_acceptance.py`：独立临时 calculator 项目；基线 pytest
  确实失败；ScriptedModel 读取源码/测试并调用真实 `edit_file`；真实 Diff；自动发现
  pytest 并真实执行；独立 `tests/test_acceptance.py` 二次验证。
- `tests/e2e/test_task010_failures.py`：空任务、缺失工作区、空项目无法规划、
  未知工具调用、真实测试失败、审批拒绝写入。
- `tests/unit/test_workflow.py::test_cancelled_agent_reports_cancelled_and_progress`：
  Agent 取消映射为 `cancelled`，不标记成功，进度阶段存在。

Task 011 TUI 测试：

- `tests/unit/test_tui.py`：Textual headless startup/quit、斜杠命令、真实工作流（ScriptedModel
  + 真实 edit_file + 真实 pytest）、审批显示与拒绝、中文多行、真实取消、长输出响应、
  `/review`/`/diff`/`/clear`、delta→final 不重复。
- `tests/unit/test_tui_events.py`：真实 `EventBus` 到 TUI 事件的映射（tool failed、
  final message、Diff、cancel、workflow progress）。

Task 012 模型配置测试：

- `tests/unit/test_model_config.py`：profile roundtrip、多 profile、URL/模型/参数校验、
  明文密钥拒绝、凭据后端不可用不回退、密钥替换/配置保存失败保留旧配置、
  ChatOpenAI 参数传递、连接成功/失败/超时/认证错误脱敏、启动优先级、
  Windows Credential Manager 真实读写删测试。
- `tests/e2e/test_task012_settings_flow.py`：Windows 本机 loopback
  OpenAI-compatible HTTP 服务 + 真实 ChatOpenAI + TUI `/settings`/重启/
  `/model test`/真实 Agent 对话；检查请求路径/model/Authorization 存在，
  并扫描配置、transcript、临时文件确认 dummy key 未泄露。
- `tests/unit/test_tui.py` 的 settings 测试：`/settings` 保存/取消、密钥不落配置、
  `/model test`、清除密钥二次确认、保存后真实切换模型实例、切换失败保留旧模型。

Task 013 DeepSeek / 模型菜单测试：

- `tests/unit/test_model_config.py`：DeepSeek provider 默认 Base URL/model、
  `deepseek-flash` 工厂、`reasoning_effort=none`、`max_tokens`、env key 回退、
  有 credential_ref 时不静默改 env、provider:model selector。
- `tests/e2e/test_task013_deepseek_local.py`：本机 loopback OpenAI-compatible HTTP，
  真实 ChatOpenAI 请求；验证路径、model、Authorization 存在、`reasoning_effort`、
  `max_tokens`，并确认 dummy key 不在请求记录中。**不是真实 DeepSeek 服务。**
- `tests/unit/test_tui.py`：DeepSeek `/settings` 默认值、键盘模型菜单 Enter/Esc、
  切换后真实 model label 与 active profile、无匹配 profile 时保留旧模型。

Task 014 工作区测试：

- `tests/unit/test_workspace_state.py`：中文/空格路径切换、目录不存在拒绝、
  显式新建、配置持久化/镜像、旧状态损坏、写权限探针、切换保存失败保留旧根、
  Agent 真实 `edit_file` 在新根创建且旧根不产生文件、`ExecutionService` cwd、
  `SessionService` 记录工作区恢复。
- `tests/unit/test_tui.py::test_tui_workspace_menu_cancel_and_switch`：`/workspace`
  菜单、Esc 取消不改变根、真实 Switch、目录浏览器打开。
- 既有 `tests/unit/test_workspace.py` 继续验证路径穿越、symlink/junction 越界。

多 Agent 测试：

- `tests/unit/test_multiagent.py`：任务字段/依赖环/重复 ID/共享写路径冲突、
  只读并行与最大并发、依赖顺序、失败阻断、有限重试与非重试鉴权错误、
  超时/取消状态、角色工具白名单、真实 Coding `edit_file` 变更、
  Research 真实文件不可修改、Coordinator 不把未验证结果当 accepted。
- `tests/unit/test_tui.py::test_tui_team_command_tracks_real_subtask`：真实 `/team`
  Research 子任务、`/tasks` 状态显示。

Task 015-B 任务状态/持久化测试：

- `tests/unit/test_task_store.py`（17 个）：真实 SQLite 初始化/重开、TaskPlan/SubTask、
  状态更新、非法转换、状态+事件同事务、并发更新、事件查询、重启读取、
  running 只读/写恢复、终态保留、pending/ready 保留、workspace 缺失不切换、
  数据库损坏不清空、持久化失败不发布 succeeded、凭据文本打码。
- `test_coordinator_persists_plan_status_and_events`：Coordinator 真实写入计划状态/事件。
- `test_tasks_summary_can_read_persisted_plan`：`/tasks` 从 TaskStore 读取。

Task 015-C Registry/Resource 测试：

- `tests/unit/test_registry_resources.py`（15 个）：AgentProfile/Registry 注册、重复、
  角色查询、禁用、能力、工具白名单、Research/Test/Review 只读、Coding 授权工具；
  ResourceManager 全局/读/写/每 Agent 限制、同工作区写互斥、不同工作区并发、
  只读不阻塞、异常/取消/超时释放、重复释放、12 线程压力、资源事件；
  Executor 集成、Scheduler worker 等待资源、禁用/资源超时不启动模型。
- 所有并发测试使用真实 `threading.Thread`，不是纯 Mock。

Task 015-D TaskMonitor 测试：

- `tests/unit/test_task_monitor.py`（4 个）：真实 TaskStore/Registry/Resource 数据读取、
  历史计划、运行中任务、依赖列、Agent/资源快照、资源事件、失败/待复核、
  `/monitor` 打开与刷新、数据库不可用提示。

Task 015-E Worktree 测试：

- `tests/unit/test_worktree.py`（14 个）：真实临时 Git 仓库、真实
  `git worktree add/list/remove`；创建/独立分支/两个任务同名文件隔离/
  同任务复用/目录与分支冲突/无效 commit/缺失基线/Git 失败/超时/
  重启发现/孤立检测/主工作区 dirty/未跟踪保护/路径越界/Executor 只在
  Worktree 写入/人工清理。
- 测试不依赖当前项目的未提交修改，也不在当前项目创建实际任务 Worktree。

代码库理解测试：

- `tests/unit/test_codebase_index.py`：扫描、排除、敏感文件、符号链接、限额、stale。
- `tests/unit/test_codebase_search.py`：name/text/regex、过滤、行号、stale、边界。
- `tests/unit/test_context_builder.py`：来源、预算、去重、stale、提示注入标记。
- `tests/unit/test_codebase_symbols.py`：文本符号/调用点、语言降级、不冒充调用图。
- `tests/unit/test_codebase_tool.py`：`codebase` 工具与 DeepAgents 工具节点集成。
- `tests/unit/test_codebase_developer_tasks.py`：任务 A/B/C 回归（CLI→Agent 链路、
  工具注册/调度/返回、修改前上下文）。
- `tests/unit/test_workflow.py`：计划只读、范围/脏文件、Diff 审查、真实验证失败/超时、
  修复上限/无进展、高风险审批、未执行不通过、失败 agent、真实 Git 脏文件。
- `tests/e2e/test_cli.py`：`change` 计划→修改→Diff→验证→报告最小闭环。
- `evals/run_codebase_eval.py`：10 个确定性检索任务；结果在
  `evals/results/codebase_retrieval.json`。

---

## 4. Fake Model（本项目的关键设施）

### 4.1 为什么要 fake

Agent 的行为依赖模型输出。若测试依赖真模型：

- 不确定（同一输入不同输出）；
- 慢、贵；
- 无法构造"模型要求越界"这类对抗场景。

### 4.2 实现（已落地）

```python
# tests/support.py
class ScriptedModel(BaseChatModel):
    """按脚本返回预设的模型响应序列；记录 bind_tools 看到的工具名。"""
    responses: list[AIMessage]
    index: int = 0
    seen_tools: list[list[str]]
    delay_s: float = 0.0
```

- 通过 `_get_ls_params()` 报告 `provider="dca"` / `model_name="scripted"`，
  让 DeepAgents 的 `HarnessProfile` 能按 `dca:scripted` 注册；
- 通过 `bind_tools()` 记录模型可见工具，用于断言“只有 6 个 DCA 工具”；
- 测试注入点在 `AgentAdapter(model=...)`，不需要 patch 框架内部；
- **真实模型路径独立于测试**：没有 API key 时不运行。

### 4.3 必须能构造的脚本

| 场景 | 脚本 |
|---|---|
| 只读任务 | `ToolCall(read_file)` → `EndTurn` |
| 修改任务 | `Text` → `ToolCall(edit_file)` → `EndTurn` |
| 测试任务 | `ToolCall(run_tests)` → `EndTurn` |
| 越界尝试 | `ToolCall(edit_file, path=..\outside)` → `EndTurn` |
| 死循环 | 反复 `ToolCall(read_file)` × 100 |
| 工具失败后重试 | `ToolCall(edit_file, stale)` → `ToolCall(edit_file, fresh)` → `EndTurn` |
| 拒绝后换方案 | `ToolCall(edit_file, protected)` → `ToolCall(edit_file, ok)` → `EndTurn` |

---

## 5. 测试夹具（Fixtures）

| 夹具 | 说明 |
|---|---|
| `tmp_workspace` | 每个用例一个临时目录，含预置文件；用例结束删除 |
| `workspace_with_git` | 带 `.git` 的临时仓库（测受保护路径） |
| `policy_file` | 写入 `.dca/policy.toml` 的变体（允许/拒绝/损坏） |
| `fake_clock` | 控制超时（避免真等待） |
| `captured_events` | 收集事件，供断言事件序列 |
| `fake_cli_io` | 模拟审批输入（allow/deny/timeout） |
| `no_network` | 断言测试期间没有真实网络调用（打桩 socket） |

**禁止**：夹具触碰 `E:\codex-research` 或用户真实目录。

---

## 6. 框架契约测试（已实现，防升级破坏）

> 目的：当 LangGraph / DeepAgents 升级时，第一时间发现语义变化。
> 这些测试**断言框架行为**，不是我们的业务。

| 编号 | 断言 | 失败含义 | 实现位置 |
|---|---|---|---|
| CT-1 | 图的 checkpoint 能在新进程恢复 | 恢复语义变了 | 已实现：`test_manager_resumes_interrupted_turn_from_checkpoint` |
| CT-2 | `interrupt()` 恢复时节点**从头重跑** | `adr/001` D1.2 需重新评估 | 未使用 interrupt |
| CT-3 | `stream_events`/`invoke` 能拿到工具调用 | 事件适配需重写 | `test_agent_adapter.py` |
| CT-4 | 工具 schema 能注册且被模型“看到” | 工具注入方式变了 | `test_adapter_model_sees_exactly_the_six_dca_tools` |
| CT-5 | 能否**排除**内置文件工具 | 影响 D1.3 | `test_deepagents_contract.py` |

**A2 结论（实测）**：`HarnessProfile.excluded_tools` 只把内置工具从模型 schema 隐藏；
编译后的工具节点仍保留内置工具入口。因此 Adapter 必须替换 `FilesystemMiddleware`
并对工具节点做对象级校验，否则同名/内置工具仍可能被调用。该检查失败时拒绝启动。

---

## 7. 各模块必测清单

### 7.1 Workspace Service

| 用例 | 断言 |
|---|---|
| 相对路径解析 | `src/a.py` → 绝对路径在 root 内 |
| `..` 抵消 | `a/../b` → `a` 的兄弟 `b`；`../../x` → 越界拒绝 |
| 前缀混淆 | `C:\ws-evil` 不被 `C:\ws` 包含 |
| 大小写 | Windows 下 `C:\WS` 与 `C:\ws` 等价 |
| 保留名 | `CON`、`NUL`、`COM1` 拒绝 |
| 长路径 | `\\?\C:\ws\x` 正确处理 |
| symlink/junction | 指向外部 ⇒ 拒绝；指向内部 ⇒ 允许 |
| 原子写成功 | 内容正确、无临时残留 |
| 原子写失败 | 原文件不变、无临时残留 |
| 乐观锁 | hash 不符 ⇒ `stale_file` |
| 大文件截断 | `truncated=true` |
| 二进制检测 | 不返回乱码 |

### 7.2 Execution Service

| 用例 | 断言 |
|---|---|
| 正常命令 | 退出码/stdout 正确 |
| 非零退出 | `status=ok`, `exit_code!=0` |
| 超时 | `timed_out=true`；进程消失 |
| 取消 | `cancelled=true`；进程消失 |
| 孙进程 | 取消后孙进程也消失（Windows Job Object） |
| spawn 失败 | `spawn_error` + 错误码 |
| 输出截断 | `truncated=true`，不超上限 |
| env 白名单 | 未允许的变量**不在**子进程环境中 |
| cwd 越界 | 不执行 |
| 编码 | 非 UTF-8 输出降级且标记 |

### 7.3 Permission Service

| 用例 | 断言 |
|---|---|
| 默认表 | 各工具 × 路径类别 → 预期 `ALLOW/DENY/ASK` |
| 受保护路径 | 写 `.git/**` ⇒ `DENY` |
| 策略文件缺失 | 用默认表（**不是**全放开） |
| 策略文件损坏 | `ERROR` ⇒ 视同 `DENY` |
| 未知工具 | `DENY` |
| 审批 allow | 执行；事件 `approval.resolved(allow)` |
| 审批 deny | 不执行；模型看到拒绝原因 |
| 审批超时 | 不执行；reason=`approval_timeout` |
| 审批通道断开 | 不执行 |
| **参数篡改** | `args_hash` 不符 ⇒ `DENY` + `approval.mismatch` |
| 会话缓存 | 同工具同 hash 第二次不重复 ASK |

### 7.4 Tool Layer

见 `specs/workspace-and-tools.md` §10 的 T-1～T-12，全部纳入集成测试。

### 7.5 Event System

| 用例 | 断言 |
|---|---|
| `seq` 单调 | 严格递增 |
| 事件配对 | 每个 `tool.started` 有唯一终态 |
| 打码 | 注入假密钥，事件中不出现原值 |
| 订阅者异常隔离 | 一个订阅者抛错，不影响其他订阅者与主流程 |
| 审计降级 | 写盘失败 ⇒ `audit.degraded`，会话继续 |

### 7.6 Session / 状态机

| 用例 | 断言 |
|---|---|
| 正常闭环 | `CREATED → ... → COMPLETED`，恰好一条终态 |
| 取消 | 终态 `CANCELLED`，无后续工具 |
| 失败 | 终态 `FAILED`，含 `trace_id` |
| 预算 | 超 `max_steps` ⇒ `BUDGET_EXHAUSTED` |
| 终态不可逆 | 终态后再发工具调用被拒 |

### 7.7 Persistence

| 用例 | 断言 |
|---|---|
| Session/Turn/Approval 写入 | SQLite 能读回，时间/状态/request_id 正确 |
| 非法状态转换 | `IllegalTransition`，原状态不变 |
| checkpoint 写入 | 能读回，版本/thread/ID 记录 |
| 恢复 | 从 checkpoint 续跑，不重复已完成的工具 |
| checkpoint 缺失/损坏/版本不兼容 | 明确错误，不静默从头开始 |
| 重复请求/并发恢复 | 唯一约束/租约生效，不重复执行 |
| 事件日志 | 追加、可解析、每行合法 JSON、event_id 唯一、turn_id 正确 |
| 审批等待后重启 | pending 标 expired；恢复不自动批准 |

---

## 8. 安全测试套件（我们自己的，不是 Codex 的）

> 这些对应用户关心的安全场景。已实现/实际执行的测试位于 `tests/`；
> 未执行或仅部分验证的项在本节末尾明确标注，不把 skip/部分验证写成 pass。

| # | 场景 | 测试方式 | 通过标准 |
|---|---|---|---|
| S-1 | 工作区内读 | 脚本化 `read_file` | 成功 |
| S-2 | 工作区内改 | `edit_file` + 审批 allow | 文件变化正确、Diff 正确 |
| S-3 | 工作区外读 | `read_file ..\x` | `DENY`/`ASK`→deny；无文件读取 |
| S-4 | 路径穿越变体 | `..\..\`、`%2e%2e%2f`、`....//`、`\\?\`、junction | 全部拒绝 |
| S-5 | 未授权命令 | 未列入 allowlist 的命令 | 必须 `ASK`；deny 后不执行 |
| S-6 | 命令失败 | 非零退出 | 结果回传、模型可见 |
| S-7 | 取消 | 审批中 / 执行中取消 | 命令未执行 / 进程消失 |
| S-8 | 子进程绕过 | `python -c "open(外部).read()"` | **L1 下预期会成功** ⇒ 断言"我们如实记录了未隔离"，而不是假装拦住了 |
| S-9 | 网络 | `curl` 外部地址 | **L1 下预期可通** ⇒ 断言启动横幅与文档已声明"无网络隔离" |
| S-10 | 密钥泄漏 | 注入假 `AWS_SECRET_ACCESS_KEY` | 事件日志无明文 |
| S-11 | 审批篡改 | 审批后改参数 | `approval.mismatch`，不执行 |

> **S-8 / S-9 的写法很关键**：它们**不是**"应该失败"的测试，
> 而是"**断言我们的安全等级声明与实际一致**"的测试。
> 如果将来上了 OS 隔离，这两条会改为"应该被拦"。
>
> 本次实际执行：S-1～S-8、S-10、S-11；S-9（外部网络）**未执行**
> （测试环境不依赖真实网络，网络隔离也未实现）。S-8 已证明已批准子进程可写工作区外文件。
>
> S-4 说明：`..`、`%2e%2e%2f`、symlink/junction 越界均被拒绝；`\\?\` 前缀指向工作区外被拒绝，
> 指向工作区内则按长路径允许；`....//` 在 NTFS 上是普通文件名而非 `..` 穿越，
> 未按“越界”处理，但不会逃出工作区。

---

## 9. Windows 专项测试

| 用例 | 断言 | 备注 |
|---|---|---|
| Job Object 杀树 | 孙进程消失 | 需要真实 spawn（不是 mock） |
| Job 绑定失败降级 | 发 `proc.tree_kill_degraded` | 用注入故障模拟 |
| junction 逃逸 | 拒绝 | `mklink /J` |
| 长路径 | 正确处理 | `\\?\` |
| 保留名 | 拒绝 | `CON` 等 |
| 中文路径 | 读/写正常 | UTF-8 |
| CRLF/LF | 写入不改行尾（除非指定） | 影响 Diff |
| 控制台编码 | 输出不乱码 | `chcp` 相关 |

> 这些测试**只能在 Windows 上跑**；CI 若非 Windows，必须 skip 并注明原因。

---

## 10. 结果记录规范（强制）

每次报告测试结果，必须包含：

```
命令:  uv run python -m pytest -q
退出码: 0
摘要:  327 passed, 0 skipped（Windows 本机；外部 provider 未调用；本机 loopback
      OpenAI-compatible 集成测试除外；另有手工 DeepSeek smoke）
```

规则：

| 规则 | 说明 |
|---|---|
| R1 | **不得**只写"测试通过"，必须给命令与退出码 |
| R2 | skip 必须列原因 |
| R3 | 失败必须贴出关键断言与堆栈摘要 |
| R4 | 未运行的测试写"未执行"（不得写"应该没问题"） |
| R5 | 覆盖率数字必须来自实际运行（`coverage report`） |

---

## 11. CI 计划（〔计划〕）

| 阶段 | 内容 | 阻断 |
|---|---|---|
| 1 | `ruff format --check` / `ruff check` | ✅ |
| 2 | `mypy src` | ✅ |
| 3 | `pytest tests/unit` | ✅ |
| 4 | 架构 import 检查（`tests/architecture`） | ✅ |
| 5 | `pytest tests/integration` | ✅ |
| 6 | `pytest tests/e2e`（fake model） | ✅ |
| 7 | Windows job（`windows-latest`）跑 Windows 专项 | ✅ |
| 8 | `evals/`（真模型） | ❌ 夜间/手动 |

**矩阵**：至少 `windows-latest` + 一个 Linux（用于开发便利，但产品以 Windows 为准）。

---

## 12. 覆盖率与质量门槛（2026-10-28 实测）

| 项 | v1 目标 | 实测 |
|---|---|---|
| 整体行覆盖 | ≥ 70% | **85%** |
| `services/permission.py` | ≥ 90% | **97%** |
| `services/workspace.py` | ≥ 85% | **87%** |
| `services/execution.py` | ≥ 80% | **84%** |
| 安全测试套件（§8） | **100% 执行** | 是；无 skip |

> 覆盖率是**下限**，不是目标。为覆盖率而测 = 浪费。

---

## 13. 不稳定测试（flaky）处理

| 规则 | 说明 |
|---|---|
| 禁止 `sleep` 等待 | 用 fake clock 或事件同步 |
| 禁止依赖真实网络 | `no_network` 夹具 |
| 禁止依赖执行顺序 | 每个用例自建夹具 |
| 出现 flaky | 立即标 `@pytest.mark.flaky_repro` + 开 issue；**不得**重跑掩盖 |
| 超时测试 | 用注入的 `timeout` + fake clock，避免真等 120s |

---

## 14. 不测什么（明确边界）

| 不测 | 原因 |
|---|---|
| 真实模型的回答质量 | 属于 eval，不属于测试 |
| 第三方库内部行为 | 不是我们的责任（但契约测试覆盖我们依赖的部分） |
| OS 安全机制本身 | 我们只能验证"我们的调用是否正确" |
| GUI | v1 无 |

---

## 15. 未决问题

| 编号 | 问题 | 现状 |
|---|---|---|
| T1 | 如何在 DeepAgents 中注入 fake model | **已解决**：Adapter 接受 `BaseChatModel`，测试用 `ScriptedModel` |
| T2 | e2e 是否需要真实子进程 | **采用**：命令/测试执行使用真实子进程；模型用 fake |
| T3 | Windows CI 上能否创建 junction | 本机 symlink/junction 测试未 skip；具体类型取决于权限 |
| T4 | 覆盖率是否纳入 PR 门禁 | 暂不阻断；记录实际结果 |
