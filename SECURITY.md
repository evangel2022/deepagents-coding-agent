# SECURITY · 安全模型与权限策略

- 版本：v1.2（**已实现 L1 内核 + 生命周期持久化**，2026-10-28）
- 适用对象：实现者、安全评审者、运维/发布负责人
- 关联：`README.md`、`ARCHITECTURE.md`、`specs/workspace-and-tools.md`、
  `specs/agent-execution-loop.md`、`specs/session-turn-lifecycle.md`、
  `specs/recovery-and-cancellation.md`、`adr/002-session-persistence.md`
- 研究依据：`E:\codex-research`，Codex commit `e344f4b6fc2ae01acc9ec0e3e0d797ffe0c00b85`

---

## 0. 实现状态与实测边界（2026-10-28）

**已实现**：L1 `strict-approval`。文件工具路径边界、受保护路径、命令审批/白名单、
环境变量白名单、超时/取消、JSONL 审计、密钥打码、Session/Turn/Approval SQLite、
LangGraph SQLite checkpoint、显式恢复、跨进程取消标记、受控 codebase 索引/搜索/上下文、
代码修改/验证工作流、shell/network 风险门、拒绝指纹与 `requires_isolation` fail-closed。

**已实测**：

- 工作区外路径、`..`、UNC/设备路径、盘符相对路径、保留名、ADS、URL 编码路径被拒绝；
- 符号链接/junction 指向工作区外被拒绝；
- 未批准命令不执行；批准后命令可执行；
- **已批准子进程可以写工作区外文件**（`test_shell_is_not_an_os_sandbox`），证明没有 OS 沙箱；
- 超时/取消后子进程停止（Job Object 生效）；
- 审批超时/取消/拒绝/参数篡改均不执行；
- 审计日志不保存完整 Diff，只保存 `diff_chars` 摘要；
- Session 恢复验证工作区真实路径与 policy hash；变化时 fail closed；
- pending approval 在恢复时标记 expired，不会自动批准；
- checkpoint 缺失/损坏/版本不兼容有明确错误；图停在 tools 节点时，仅当 pending/expired
  审批证明副作用尚未开始时才允许重入，并重新审批；否则拒绝恢复。

**未实现**：L0、OS 文件/网络隔离、guard 图节点、审批时 Diff 预览、
OS 进程存活探测、exactly-once。

### 0.1 持久化文件的安全属性

| 文件 | 内容 | 保护 |
|---|---|---|
| `.dca/state.db` | 任务文本、Turn 状态、审批摘要 | 继承工作区 ACL；未额外加密/收紧 |
| `.dca/sessions/<id>/events.jsonl` | 事件、命令文本、工具摘要 | 同上；Diff 全文不入审计 |
| `.dca/sessions/<id>/checkpoints.sqlite` | LangGraph 图状态/消息 | 同上；可能包含对话内容 |

- 三者都可能含敏感信息；不应放在共享目录。
- checkpoint 使用 LangGraph 默认 serde；**本地 DB 被篡改有反序列化风险**，
  应限制 `.dca` 写入权限。
- 不把 API key/环境变量全量写入 checkpoint 或事件；但用户任务文本可能含秘密，
  当前未对 state.db/checkpoint 做内容级打码。

### 0.2 Codebase Understanding 的安全边界

- `codebase` 是只读工具；路径先经 `WorkspaceService.resolve` + Permission。
- 索引只扫描授权工作区；不跟随 symlink/junction/reparse point。
- 默认排除 `.git`、虚拟环境、缓存、构建输出；按文件名排除 `.env`/密钥/凭据文件。
- 单文件 ≤512 KiB、总扫描 ≤50 MiB、文件数 ≤5000；超限标记 `truncated`。
- 敏感文件只按**名称**排除，不是内容扫描；未匹配名称的秘密仍可能被索引。
- 代码/注释/文档/`AGENTS.md` 一律标记 `untrusted_content=true`；
  常见提示注入短语标记 `suspicious_instruction=true`，但**不保证模型不服从**。
- 搜索结果不默认返回完整文件；片段有大小上限。
- 正则由 Python `re` 执行，**没有超时隔离**；通过 query/字节/结果上限降低风险，
  不声称对灾难性回溯完全安全。
- `map`/`search`/`context` 的路径和摘要按工作区数据保护；索引当前只驻留内存。

### 0.3 Code Change Workflow 的安全边界

- 写入前先经现有 `WorkspaceService.resolve` + Permission，再由可选 `write_scope`
  检查计划范围；越界/受保护/脏目标返回结构化拒绝，不写文件。
- 基线记录 Git status 和有界 SHA-256；目标已有未提交修改时不覆盖，不自动
  stash/checkout/reset/clean。
- 不跟随 symlink/junction；不使用 shell；验证命令是显式 argv。
- 高风险计划（安全/权限/凭据/删除/迁移等）在 Agent 前停止，除非显式
  `--human-approved`；工具级 ASK 仍照常走审批。
- DiffReviewer 阻断范围外修改、删除、秘密、`shell=True`、`eval/exec`、脏目标修改。
- 没有 OS 沙箱；验证命令仍可访问工作区外资源。没有 exactly-once；修复重试和
  外部命令可能重复副作用。
- 规划阶段只读；但基线后到写入之间没有 OS 级文件锁，存在并发写入竞态。
- 报告包含 Diff/命令输出摘要，可能含敏感项目内容；按工作区数据保护。

### 0.4 权限/执行加固与威胁模型

- `Policy` 新增 `allow_shell` / `allow_network`，默认均为 **false**；即使命令在
  allowlist 中，明显 shell 解释器/网络客户端也强制 ASK，而不是自动执行。
- 被用户拒绝/超时/审批异常的写或执行操作会记录**本会话拒绝指纹**；同一
  `run_command`/`run_tests` 执行请求即使换工具路径也会 `previously_denied`。
- `env_extra` 拒绝受保护名称和常见凭据类环境变量名（`*KEY*`/`*TOKEN*`/
  `AWS_*`/`OPENAI_*` 等）。
- 受保护路径扩展到 `.ssh`/`.aws`/`.azure`/`.gcloud`/`.kube`、`.netrc`、
  `.npmrc`、`.pypirc`、`.git-credentials`、`*.p12/*.pfx/*.jks/*.keystore`。
- `ExecutionService` 新增 `requires_isolation=True`：没有 OS 后端时返回
  `isolation_unavailable`，不启动宿主机进程。
- 本机只读探测发现 Docker CLI 与 `wsl.exe` 存在，但未验证 daemon/隔离发行版/
  Windows Sandbox；**未接入任何 OS 隔离后端**。
- 威胁模型、剩余风险和测试映射见
  [`specs/security-execution.md`](specs/security-execution.md)。

### 0.5 模型 API Key 与配置边界

- 普通配置 `<workspace>\.dca\model-config.json`（TUI）或库级 `%APPDATA%\dca\config.json`
  只含 provider/model/URL/参数/credential_ref，**不含 API key**。
- Windows 使用 Credential Manager（`CredWriteW/CredReadW`）；后端不可用时拒绝保存，
  不回退为明文。
- 无 `credential_ref` 时允许 `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` 进程环境变量回退；
  env key 不写入配置，但同一用户/进程环境可能读取它。
- API key 不显示在 TUI（password 输入），不写入事件/日志/错误；连接错误用
  `redact_text` 并额外替换完整 key。
- 同一 Windows 用户账户下的其他程序仍可能访问该凭据，Credential Manager 不是
  跨账户/恶意软件隔离。
- 旧配置若含 `api_key`/`key` 字段会拒绝读取并提示手动迁移，不会自动删除用户数据。
- 详见 [`docs/MODEL_CONFIG.md`](docs/MODEL_CONFIG.md)。

### 0.6 多 Agent 边界

- Research/Review/Test 子 Agent 使用只读 Session 和角色工具白名单；
- Coding 子 Agent 只能通过 `ChangeSetManager` 的 `write_paths` 写文件；
- 共享工作区的写任务串行（`max_write_concurrency=1`），没有并行写；
- 没有独立 worktree 时，不做自动 merge；共享写路径无依赖会拒绝计划；
- 子 Agent 仍共用同一 Windows 用户和进程文件权限；不是 OS 沙箱；
- DeepAgents 原生 `task` 工具当前未启用；不能声称使用其隔离能力；
- 底层取消是 CancelToken best-effort，不能保证立即中断在途模型请求。
- 详见 [`docs/MULTI_AGENT.md`](docs/MULTI_AGENT.md)。

### 0.7 多 Agent 任务持久化

- TaskStore 位于 `<workspace>\.dca\multiagent.db`，与 Session `state.db` 分开；
- 不保存 API Key、访问令牌或不必要的完整模型上下文；
- 自由文本和事件 payload 经过 redact_text/redact；
- SQLite 使用参数化 SQL、WAL、busy timeout 和 `BEGIN IMMEDIATE`；
- 状态与事件同事务；写入失败不得把任务报告为成功；
- 数据库损坏时报错，不自动清空；
- 恢复 running 写任务只标 needs_review，不自动重跑。
- 详见 [`docs/TASK_STATE.md`](docs/TASK_STATE.md)。

### 0.8 AgentRegistry 与 ResourceManager

- AgentProfile 不保存 API Key/密码/令牌；
- allowed_tools 必须是 `ROLE_TOOLS[role]` 子集，Research/Test/Review 强制只读；
- `edit_file` 权限仍由 Session/ToolContext/PermissionService/ChangeSetManager 真正执行；
- 子 Agent 不能通过 Profile 自行扩大权限；
- ResourceManager 只做并发与工作区写锁，不替代 PermissionService；
- 同一工作区写任务互斥；不同工作区写任务仍受全局/写上限；
- 等待资源支持取消/超时，失败时不启动 Agent；
- Lease 释放幂等，异常路径通过上下文管理器释放；
- 底层模型线程若无法中断，不强行释放 Lease 让第二个写任务进入，避免并发写。
- 详见 [`docs/TASK015C_ARCHITECTURE.md`](docs/TASK015C_ARCHITECTURE.md)。

### 0.9 TaskMonitor 事件

- TaskMonitor 只读 TaskStore/AgentRegistry/ResourceManager；
- 资源事件只保存 task/plan/agent/workspace/write/timestamp/等待时长；
- 不保存模型消息、API Key、完整敏感上下文；
- Monitor 的当前资源快照是瞬时数据，不保证重启恢复；
- 数据库不可用时显示错误，不伪造空成功状态；
- 详见 [`docs/TASK015D_ARCHITECTURE.md`](docs/TASK015D_ARCHITECTURE.md)。

### 0.10 Git Worktree 隔离

- Worktree 路径限制在仓库 `.dca/worktrees` 下；
- task_id/分支名使用正则校验；
- Git 命令使用 argv、固定 cwd、超时和捕获输出，不使用 shell；
- 默认要求主工作区 clean；基线为明确 commit，并检查必需代码路径；
- 不覆盖已存在目录/分支；
- 不自动删除 Worktree；
- 人工清理必须 `confirm=True`，active/dirty/untracked 拒绝；
- 只读 Agent 不改用 Worktree；
- 详见 [`docs/TASK015E_ARCHITECTURE.md`](docs/TASK015E_ARCHITECTURE.md)。


---

## 1. 目的

定义第一版（Windows CLI）的：

1. 安全等级与**如实披露**方式；
2. 权限策略的四种结果与判定点；
3. 审批流程与取消语义；
4. 工作区/命令/网络/机密的边界；
5. 异常路径与 fail-closed 清单。

---

**适用范围**：本产品的安全等级定义、权限判定、审批流、工作区/命令/网络/机密边界、审计与 fail-closed 行为。
**不适用**：Codex 自身的安全评估（见 `E:\codex-research`）、企业内网/终端安全策略。

---
## 2. 我们**不**声称什么（先读这一节）

> 违反本节 = 虚假宣传。任何文档、UI、README 都不得暗示超出本节的能力。

| 不声称 | 原因 |
|---|---|
| ❌ “沙箱隔离” | v1 只有**审批 + 路径策略 + 审计**，没有 OS 级文件/网络隔离 |
| ❌ “模型无法访问工作区外文件” | shell 子进程可执行任意程序；只有 OS 隔离能拦（研究 E11/E13） |
| ❌ “网络被阻断” | 未启用 OS 过滤前，子进程可直连（研究 E13） |
| ❌ “取消后一定没有残留进程” | Windows 进程树终止是 best-effort（研究 E14）；我们会尽力并**记录降级** |
| ❌ “审批 = 安全” | 审批只保证“人有机会拒绝”，不保证命令无害 |
| ❌ “Codex 通过了这些安全测试” | 本研究**零测试执行**（研究 E15） |

**允许声称**：

- ✅ 所有文件操作经过统一路径解析与策略判定；
- ✅ 所有命令执行有超时、取消、审计；
- ✅ 越界尝试会被拒绝并留痕；
- ✅ 我们会**打印当前安全等级**并说明其含义。

---

## 3. 威胁模型

### 3.1 资产

| 资产 | 说明 |
|---|---|
| 用户工作区代码 | 被误改/误删的代价最高 |
| 本机其他文件 | 凭据、SSH key、浏览器数据等 |
| 本机可用性 | 进程泄漏、磁盘写满、系统目录被改 |
| 凭据 | 环境变量中的 API key、token |
| 审计可信度 | 事后复盘的唯一依据 |

### 3.2 攻击者/风险源

| 来源 | 场景 |
|---|---|
| **模型误用** | 路径写错、命令写错（最常见） |
| **提示注入** | 仓库里的恶意 README/issue 让模型去读 `.env` 或外联 |
| **模型幻觉** | 编造不存在的文件路径、编造测试已通过 |
| **用户误批准** | 审批 UI 信息不足导致“看都没看就同意” |
| **子进程逃逸** | 通过 `python -c`、`npm postinstall` 等绕过应用层检查 |
| **框架缺陷** | LangGraph/DeepAgents 升级导致审批语义变化 |

### 3.3 信任边界

```
[可信]  本仓库代码 / 策略文件 / 审计日志
   │
   │  ← 边界 B1：模型输出（不可信）
   ▼
[不可信] 模型生成的工具调用参数（路径、命令、内容）
   │
   │  ← 边界 B2：工具层（唯一收口）
   ▼
[受控]  工具层 → Permission → Workspace / Execution
   │
   │  ← 边界 B3：OS（v1 无硬隔离）
   ▼
[半可信] 子进程与文件系统
```

**B1 是核心**：模型的一切输出都必须经过 B2 的策略判定，**不得**直接进入 OS 调用。

---

## 4. 安全等级（必须如实打印）

| 等级 | 组成 | 能拦什么 | 拦不住什么 | v1 默认 |
|---|---|---|---|---|
| **L0 `approval-only`** | 路径策略 + 命令审批 + 审计 | 明显越界路径、未批准的命令 | 子进程任意文件访问、网络、环境变量泄漏 | — |
| **L1 `strict-approval`** | L0 + 危险命令黑名单 + 命令全文展示 + 环境白名单 | 高危命令、明显的凭据读取 | 同上 | ✅ **v1 默认** |
| **L2 `os-isolated`** | L1 + OS 级隔离（受限令牌 / 容器 / WSL） | 子进程文件/网络越界 | OS 自身漏洞 | 不在 v1 |

**启动时必须打印**（示例，〔计划〕）：

```
安全等级: L1 strict-approval
  已启用: 工作区路径策略 / 命令审批 / 审计日志 / 环境变量白名单
  未启用: 操作系统级文件与网络隔离（子进程仍可访问工作区外资源）
```

〔决策〕默认 L1。允许 `--security-level L0` 降级，但**必须**在启动与审计中记录降级理由。

---

## 5. 权限模型

### 5.1 四种结果（缺一不可）

| 结果 | 含义 | 用户可见 |
|---|---|---|
| `ALLOW` | 直接执行，不打扰用户 | 事件流可见 |
| `DENY` | 拒绝执行，说明原因 | 是（含原因 + 建议） |
| `ASK` | 暂停等待审批（超时/断开 ⇒ `DENY+Abort`） | 是（含完整参数） |
| `ERROR` | 策略本身无法求值（文件损坏、未知工具） | 是（fail-closed） |

> 研究对照：Codex 的 `ExecApprovalRequirement` 也是三态 `Skip / NeedsApproval / Forbidden`
> （`docs/07` §10.3）。我们增加 `ERROR` 以强制 fail-closed 显式化。

### 5.2 判定输入（全部显式，不允许隐式默认）

| 输入 | 来源 | 说明 |
|---|---|---|
| 工具名 | 工具注册表 | 未知工具 ⇒ `DENY` |
| 规范化后的目标路径 | `WorkspaceService.resolve()` | **先解析再判定**，不可用原始字符串 |
| 操作类型 | 工具声明（read/write/exec） | |
| 命令 argv / 脚本全文 | 工具参数 | 用于命令策略与审计 |
| 当前安全等级 | 启动配置 | |
| 策略文件内容 | 工作区 `.dca/policy.toml`（〔计划〕） | 缺失 ⇒ 用内置默认（不是“全放开”） |
| 会话级授权缓存 | Permission | 仅缓存**用户明确批准过**的同构调用 |

### 5.3 默认策略表（v1）

| 操作 | 目标 | 默认结果 | 依据 |
|---|---|---|---|
| `read_file` | 工作区内、非受保护 | `ALLOW` | 低风险 |
| `read_file` | 工作区外 | **`DENY`**（v1 实现比原设计更严格） | 高危：可能读凭据 |
| `read_file` | 受保护（见 §5.4） | `DENY` | 凭据风险 |
| `list_dir` / `glob` / `grep` | 工作区内 | `ALLOW` | 低风险 |
| `write_file` / `edit` | 工作区内普通文件 | `ASK`（首次）→ `ALLOW`（同文件本会话已批准） | 中风险 |
| `write_file` / `edit` | 工作区外 | `DENY` | 高危 |
| `write_file` / `edit` | 受保护（§5.4） | `DENY` | 高危 |
| `run_command` | 只读类（如 `git status`、`ls`） | 按策略：`ALLOW` | 需规则文件显式列入 |
| `run_command` | 其他任意命令 | `ASK`（展示全文） | 高危 |
| `run_tests` | 项目已配置的测试命令 | `ASK`（首次）→ `ALLOW`（本会话同命令） | 中风险 |
| 任意 | 策略无法求值 | `ERROR` ⇒ 视同 `DENY` | fail-closed |

### 5.4 受保护路径（写与读都受限）

〔决策〕以下路径**默认拒绝**（可被策略显式放开，但放开需用户确认）：

```
<workspace>/.git/**            # 元数据（研究：Codex 只防写，我们读写都防）
<workspace>/.dca/**            # 我们自己的状态（日志/临时/策略）
<workspace>/.env, *.pem, *.key, id_rsa*   # 常见凭据文件名
<home>/.ssh/**, <home>/.aws/**, <home>/.codex/**   # 用户级凭据（工作区外，天然 ASK/DENY）
```

> 研究对照：Codex 的保护是 `PROTECTED_METADATA_PATH_NAMES = [".git",".agents",".codex",".aws"]`，
> **只作用于写**（`docs/06` §5）。我们扩大了范围，这是**有意偏离**，需在 ADR 中记录理由。

### 5.5 路径解析算法（唯一入口）

〔决策〕`WorkspaceService.resolve(raw) -> ResolvedPath | Raises`：

```
1) 拒绝 NUL 字节与非法字符
2) 展开 ~ ?  —— 仅当策略允许；默认拒绝
3) 统一分隔符为 Windows 形式（但保留原始字符串供审计）
4) 若为相对路径：基于 session 的 workspace_root 拼接
5) 词法规范化：消除 . 与 ..（不访问文件系统）
6) 解析符号链接/junction：**仅用于判定**，不改变写入目标
   - 若解析后目标仍在 root 内 → 允许按逻辑路径操作
   - 若解析后目标在 root 外 → 拒绝（记录 real_target）
7) 段边界包含判定（大小写不敏感），禁止前缀混淆
   - 正确：C:\ws 不包含 C:\ws-evil
8) 受保护路径匹配
9) 返回 {logical_path, real_path, exists, sha256_optional}
```

**禁止**：
- 用 `startswith()` 做包含判定（必须按路径段）；
- 只做词法检查就认为安全（symlink 需单独处理）；
- 解析失败时“尽力而为”。

〔待验证〕Windows junction / hardlink / 8.3 短名 / `\\?\` 前缀的处理方式
（研究 Q36：Codex 侧也缺这部分测试）。

---

## 6. 审批流程

### 6.1 位置（对应 `adr/001` D1.2）

〔决策〕设计位置是 **guard 图节点**。**v0.2.0 实际实现**为 Tool Layer 在调用
Workspace/Execution **之前**同步调用 `PermissionService.evaluate`：

```
... → model → (有工具调用?) → Tool Layer → Permission(allow/deny/ask) → 副作用 → model
```

- 本版使用 LangGraph `SqliteSaver` checkpoint，但**不使用 `interrupt()`**；
  审批是同步的，恢复时重新检查当前权限/审批，不复用历史批准；
- 审批通过后仍会重新计算 `args_hash`，不一致则拒绝；
- guard 图节点列入未实现项，不冒充已实现。

### 6.2 绑定（防“批准 A 执行 B”）

〔决策〕审批记录必须包含并校验：

| 字段 | 作用 |
|---|---|
| `tool_call_id` | 与模型的调用一一对应 |
| `tool_name` | 防止换工具 |
| `args_hash` | 参数指纹（规范化后的 SHA-256） |
| `session_id` / `turn_id` | 防跨会话重放 |
| `approval_id` | 持久化审批记录的唯一 ID |
| `expires_at` | 防长期有效 |

审批请求/结果写入 `.dca/state.db`：pending → allowed/denied/cancelled/expired/error。
恢复时 pending 一律过期；新的工具调用重新检查当前 policy 并重新请求审批，
**不得仅凭 checkpoint 或历史 approval 自动批准**。

执行前**重新计算** `args_hash` 并比对；不一致 ⇒ `DENY` + `approval.mismatch` 事件。

### 6.3 超时 / 断开 / 取消

| 情形 | 行为 |
|---|---|
| 审批超时（默认 10 分钟，可配） | 视为 `DENY`，原因 `approval_timeout` |
| CLI 进程消失 | 审批通道关闭 ⇒ 视为 `DENY` |
| 用户按 Ctrl-C | 取消整个 turn；审批变为 `DENY(cancelled)`；**命令不执行** |
| 用户选择“本会话允许同类” | 写入会话缓存，**仅匹配同工具 + 同 `args_hash` 模板** |

> 研究对照：Codex 的审批是 `oneshot` + 发送端丢弃 ⇒ `Abort`（`docs/03` §7）。
> 我们保留“通道断开 ⇒ 拒绝”的语义，这一点与 Codex 一致。

### 6.4 审批 UI 必须展示

- 工具名、**完整**路径（逻辑路径 + 解析后的真实路径，若不同）；
- 命令的**完整文本**（不得截断；超长时折叠但可展开）；
- 将要修改的文件清单 + Diff 预览；
- 风险提示（例如“此命令可写工作区外文件”“当前无 OS 隔离”）。

**当前缺口**：v0.2 的审批显示路径/模式/长度与命令 argv，**未显示完整 Diff 预览**；
这是已知安全/可用性缺口，不声称已满足本节。审计仍保留执行后的 Diff（CLI/内存），
但审计 JSONL 只存 Diff 摘要。

---

## 7. 命令执行安全

### 7.1 argv 规则

〔决策〕

| 规则 | 说明 |
|---|---|
| 默认 `shell=False` | 用显式 `argv: list[str]` |
| shell 仅在必要时 | 例如 `pytest -k "a and b"` 之类的简单参数不需要 shell |
| 必须 shell 时 | 显式标注 `uses_shell=True`，走 `ASK`，并把脚本全文写入审计 |
| 禁止 `shell=True` + 模型字符串拼接 | 这是最常见的注入面 |
| cwd 固定 | 必须在工作区内（`CommandSpec.cwd` 经 `resolve()`） |

### 7.2 环境变量（白名单）

〔决策〕默认只注入：

```
PATH, SystemRoot, TEMP, TMP, USERPROFILE, LOCALAPPDATA, APPDATA,
NUMBER_OF_PROCESSORS, PATHEXT, COMSPEC, LANG/LC_*（可选）
+ DCA_SESSION_ID, DCA_TURN_ID（便于审计关联）
```

**禁止**默认全量继承。若用户需要额外变量，必须在策略中显式列出。

> 研究对照：Codex 默认 `inherit: All` + `ignore_default_excludes: true`（研究 E12），
> 即默认会把 `OPENAI_API_KEY` 等传给子进程。**我们明确不照抄。**

### 7.3 超时与终止

| 项 | 决策 |
|---|---|
| 默认超时 | 命令 120s；测试 600s（可配） |
| 超时行为 | 终止进程树 → `exit_code=124` 语义 → `tool.exec.timeout` 事件 |
| 取消行为 | 终止进程树 → `cancelled=true` → `tool.exec.cancelled` 事件 |
| 树终止 | Windows: Job Object；失败则降级单进程 + `proc.tree_kill_degraded` |
| 输出上限 | 单流 256 KiB，超出截断并标记 `truncated=true` |

〔待验证〕Job Object 绑定率与失败模式（`adr/001` A4）。

---

## 8. 网络

〔决策〕v1 **不做**网络隔离，但必须：

1. 在 `SECURITY.md`、`README`、启动横幅中**明确声明**“未启用网络隔离”；
2. 审计记录“该命令可能访问网络”（对未知命令标注 `network_risk=unknown`）；
3. 预留 `CommandSpec.network_policy` 字段（v1 恒为 `unrestricted`，仅用于日志）。

〔待验证〕L2 阶段采用何种 OS 机制（Windows 防火墙 / WFP / 容器）。

> 研究对照：Codex 有代理 + OS 双层网络限制，但 MCP 与托管工具不受约束（研究 E13）。
> 我们 v1 不引入代理，避免“看起来有网络策略、实际可绕过”的错觉。

---

## 9. 机密与日志

| 规则 | 说明 |
|---|---|
| 事件 payload 禁止明文密钥 | 写入前经 `redact()`：匹配 `*KEY*`/`*TOKEN*`/`*SECRET*`/`*PASSWORD*` 的值一律 `***` |
| 命令全文**要**记录 | 审计需要；但命令里若含疑似密钥，打码 |
| 文件内容不整体入日志 | 只记录路径、hash、字节数；完整 Diff 只在 CLI/内存事件，审计存 `diff_chars` 摘要 |
| 日志位置 | 工作区内 `.dca/sessions/<id>/events.jsonl`（已实现） |
| 状态/checkpoint 位置 | `.dca/state.db`、`.dca/sessions/<id>/checkpoints.sqlite` |
| 日志/权限 | 继承工作区 ACL；**未额外收紧为仅当前用户可读**（限制项） |

---

## 10. 审计

| 必须记录 | 字段 |
|---|---|
| 事件信封 | `event_id`、`session_id`、`turn_id`、seq、UTC 时间、类型 |
| 会话开始/结束 | `session_id`、安全等级、工作区根、模型标识 |
| 每次工具调用 | 工具名、args_hash、完整参数（打码后）、结果状态 |
| 每次审批 | `approval_id`、`tool_call_id`、决定、来源（用户/缓存/策略）、耗时 |
| 每次命令执行 | argv、cwd、env 名称列表（**不含值**）、退出码、耗时、是否截断 |
| 每次路径拒绝 | 原始输入、解析结果、拒绝原因、匹配到的规则 |
| 恢复/取消 | Turn 状态、checkpoint 引用、取消原因、恢复次数 |
| 降级 | `audit.degraded` / `proc.tree_kill_degraded` / `persistence_error` |

**不可审计的会话必须在 UI 上标注**（不允许假装有审计）。

---

## 11. 异常路径清单（fail-closed）

| 情形 | 期望行为 |
|---|---|
| 策略文件解析失败 | `ERROR` ⇒ 拒绝所有非只读操作，并提示修复 |
| 未知工具 | `DENY` |
| 路径解析抛异常 | `DENY` |
| 审批通道不可用 | `DENY` |
| 事件系统崩溃 | 降级：继续执行但标记 `audit_degraded`；**或**（严格模式）中止 |
| 磁盘满 / 写失败 | 回滚已写内容；`ExecutionError`；不静默 |
| 进程 spawn 失败 | `SpawnError` + Win32 错误码 |
| 取消时进程不响应 | 强制 terminate；记录 `tree_kill_degraded` |

---

## 12. Windows 专项

| 项 | 决策 / 现状 |
|---|---|
| 路径大小写 | 比较时 ASCII 大小写不敏感（保持与 NTFS 一致） |
| 长路径 | 支持 `\\?\` 前缀；解析后统一为普通路径 |
| junction / symlink | 解析后判界；写操作**不跟随**（写逻辑路径，除非策略允许） |
| 保留名 | `CON`/`NUL`/`AUX`/`COM1..9`/`LPT1..9` 直接拒绝 |
| 环境变量 | `PATH` 等必须保留；其余白名单 |
| 进程 | Job Object 优先；`CREATE_NEW_PROCESS_GROUP` |
| 编码 | 子进程输出按 UTF-8 解码，失败则替换并标记 `encoding_lossy=true` |

> 研究对照：Codex 在 Windows 上默认无 OS 沙箱，但会用“强制审批”兜底（研究 E11）。
> 我们同样以审批兜底，并**额外**打印安全等级。

---

## 13. 安全等级升级路径（不在 v1）

| 里程碑 | 内容 | 前置 |
|---|---|---|
| M-sandbox-1 | 受限令牌 / AppContainer 隔离文件 | `adr/004` + Windows 验证 |
| M-sandbox-2 | 网络隔离（防火墙规则） | M-sandbox-1 |
| M-sandbox-3 | 容器/WSL 执行 | 产品形态评估 |

---

## 14. 未验证项（2026-10-28 状态）

| 编号 | 未验证 | 状态 |
|---|---|---|
| S1 | Job Object 是否可靠杀树 | **部分验证**：超时/取消后子进程停止心跳；孙进程未单独断言 |
| S2 | junction 逃逸是否被拦 | **已验证**：symlink/junction 越界测试通过 |
| S3 | 8.3 短名是否能绕过路径判定 | **未验证** |
| S4 | 环境白名单是否够用 | **部分验证**：Python/pytest 可运行；git/node 未测 |
| S5 | 事件打码是否会漏 | **已验证**：假密钥不出现；仅为启发式 |
| S6 | 审批超时是否真能中断 | **已验证**：0.2s 超时拒绝，命令未执行 |
| S7 | checkpoint 是否可恢复且不重跑已完成工具 | **已验证**：节点恢复/工具计数测试；审批等待中杀进程可重入并重新审批；无 pending/expired 证据时拒绝 |
| S8 | 崩溃期间 OS 子进程是否仍存活 | **未验证**：没有 OS 进程存活探测；只记录/终止受管理进程 |
| S9 | shell/network allowlist 风险门 | **已验证**：默认强制 ASK；policy 显式 true 才允许 allowlist |
| S10 | 拒绝后换工具路径重试 | **已验证**：拒绝指纹使 `run_tests` 复用同一 argv/cwd 时 `previously_denied` |
| S11 | 敏感 env override | **已验证**：`OPENAI_API_KEY` 等被拒绝为 `invalid_env` |
| S12 | 扩展凭据路径 | **已验证**：`.ssh`、`.aws`、`.netrc`、`.npmrc`、`*.p12` 等被标记 |
| S13 | 无隔离时 `requires_isolation` | **已验证**：返回 `isolation_unavailable`，不启动进程 |
| S14 | Docker/WSL/Windows Sandbox 隔离 | **未验证/未接入**：仅检测到 CLI/可执行文件；未验证 daemon/功能 |

---

## 15. 参考

- 研究：`E:\codex-research\docs\{03,06,07,11}`、`evidence/open-questions.md`（Q36/Q40/Q41/Q42/Q44 与本文直接相关）
- Codex commit：`e344f4b6fc2ae01acc9ec0e3e0d797ffe0c00b85`
- 本文档引用 Codex 行为均为〔证据〕；我们的策略均为〔决策〕。
