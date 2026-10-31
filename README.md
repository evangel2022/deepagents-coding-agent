# DCA · DeepAgents Coding CLI（最小执行内核）

- 版本：0.2.0
- 状态：**可运行的最小内核**（Windows CLI，单 Agent，串行工具）
- 引擎：DeepAgents `0.7.32` + LangGraph `1.2.18`
- 安全等级：**L1 strict-approval**（审批 + 路径策略 + 审计）

> 本项目的研究依据在 `E:\codex-research`（只读）。设计基线见 `AGENTS.md`、
> `ARCHITECTURE.md`、`SECURITY.md`、`adr/001-engine-choice.md` 与 `specs/`。

---

## 1. 这是什么

一个本机编程 Agent CLI：

- 接收一条编程任务；
- 在显式指定的工作区中读取/搜索/修改文件；
- 在人工审批或策略白名单下执行 argv 命令、运行测试；
- 显示 Agent 进度、文件变更 Diff、测试结果；
- 返回明确的退出码；
- 把事件写入 `.dca/sessions/<id>/events.jsonl`；
- 把 Session/Turn/Approval 写入 `.dca/state.db`，把 LangGraph checkpoint 写入
  `.dca/sessions/<id>/checkpoints.sqlite`；
- 支持显式恢复 `interrupted` Turn、跨进程取消标记与状态查询。

首版是**单 Agent、串行工具执行**，没有多 Agent、云端执行或桌面 UI。

---

## 2. 安全定位（必读）

**L1 不是操作系统级沙箱。** 它只提供：

- 文件工具的路径边界（工作区内、拒绝受保护路径、拒绝符号链接/junction 越界）；
- 命令审批 / 命令白名单；
- shell 解释器与明显网络客户端的风险门（默认强制审批，`allow_shell`/`allow_network` 默认 false）；
- 被拒绝执行的本会话拒绝指纹（不能换 `run_tests` 路径重试同一 argv/cwd）；
- 命令超时、取消与 best-effort 进程树终止；
- 环境变量白名单，拒绝凭据类 `env_extra` 名称；
- `requires_isolation` 无后端时 fail-closed；
- JSONL 审计与密钥打码。

**不能**声称：

- 已批准的子进程不能访问工作区外文件（它能；测试 `test_shell_is_not_an_os_sandbox` 明确证明了这一点）；
- 网络被阻断；
- 取消后一定没有残留进程（Windows 进程树终止是 best-effort）；
- 审批等于安全（审批只保证“人有机会拒绝”）。

启动时 CLI 会打印以上等级与“未启用”项；`dca doctor` 也会如实显示。

---

## 3. 环境与安装

已在 Windows 10 Enterprise / Python 3.12.13 / uv 0.12.3 上实际验证。

```powershell
cd E:\deepagents-coding-agent
uv sync --all-groups
uv run dca doctor
uv run dca --version
```

`.python-version` 固定为 `3.12.13`；`pyproject.toml` 声明 `requires-python = ">=3.11,<4"`。
DeepAgents 0.7.32 的 PyPI 元数据支持 3.11–3.14，但本仓库只在 3.12.13 上执行过测试。

如果 `uv` 缓存目录不可写，可临时指定工作区内缓存：

```powershell
$env:UV_CACHE_DIR = "$PWD\.uv-cache"
uv sync --all-groups
```

---

## 4. 模型配置

`dca run` **必须**显式指定模型。以下模型名只是 `provider:model` 格式示例，
具体名称与可用性以 provider 文档为准（本机已做一次 DeepSeek smoke，其他 provider 未验证）：

```powershell
# DeepAgents 自带 anthropic / google-genai provider
uv run dca run "读取 README 并总结" --cwd . --model anthropic:claude-sonnet-4-5

# 或使用环境变量
$env:DCA_MODEL = "anthropic:claude-sonnet-4-5"
uv run dca run "把 hello.txt 中的 world 改成 DCA" --cwd .
```

OpenAI provider 需要额外安装可选依赖：

```powershell
uv sync --extra openai
uv run dca run "..." --model openai:gpt-5
```

DeepSeek 可通过 OpenAI-compatible 端点运行（2026-10-28 已用一个临时工作区做过
真实模型 smoke；交互式审批 UI 未在无 TTY 环境验证）：

```powershell
uv sync --all-groups --extra openai
$env:OPENAI_API_KEY = "<your-deepseek-key>"
$env:OPENAI_BASE_URL = "https://api.deepseek.com/v1"
uv run dca run "读取 README 并总结" --cwd . --model openai:deepseek-chat
```

模型 API key 由对应 LangChain provider 读取其标准环境变量（例如
`ANTHROPIC_API_KEY` / `OPENAI_API_KEY`）。

> **模型验证状态**：2026-10-28 已用 DeepSeek 的 OpenAI-compatible endpoint
> 通过 `ChatOpenAI` 手工跑通一次真实任务（见 §7.2）；Anthropic/OpenAI 等 provider
> 未验证。模型名与 API key 由用户环境负责；key 不写入仓库或事件日志。

---

## 5. CLI

```text
dca run [task ...] [--task-file PATH] [--cwd DIR] [--model MODEL]
        [--security-level L1] [--max-steps N] [--timeout SECONDS]
        [--approval-timeout SECONDS] [--command-timeout SECONDS]
        [--test-timeout SECONDS] [--read-only] [--non-interactive] [--quiet]
        [--request-id ID]

dca change [task ...] [--task-file PATH] [--cwd DIR] [--model MODEL]
           [--allow-file PATH ...] [--verify-command ARGV ...]
           [--max-repairs 0..3] [--human-approved]
           [--timeout SECONDS] [--approval-timeout SECONDS]
           [--non-interactive] [--quiet]

dca tui [--cwd DIR] [--model MODEL] [--allow-file PATH ...]
        [--max-repairs 0..3] [--read-only]
        [--max-steps N] [--timeout SECONDS] [--approval-timeout SECONDS]

dca session list [--cwd DIR]
dca session show SESSION_ID [--cwd DIR]
dca session recover SESSION_ID [--cwd DIR]
dca resume TURN_ID [--cwd DIR] [--model MODEL]
dca cancel TURN_ID [--cwd DIR] [--reason REASON]

dca doctor [--cwd DIR] [--model MODEL]
```

| 参数/命令 | 说明 |
|---|---|
| `task` / `--task-file` | 二选一；任务文本必须非空 |
| `--cwd` | 工作区根目录；必须是已存在的目录 |
| `--model` / `DCA_MODEL` | 必填的模型标识 |
| `--request-id` | 幂等请求 ID；同 ID 已完成 Turn 不会被重复执行 |
| `dca change` | 计划、范围控制、实际 Diff 审查、真实验证、最多 3 次修复、结构化报告 |
| `dca tui` | Textual 交互式 TUI：聊天、状态、审批、Diff、斜杠命令、取消 |
| `--allow-file` | `change` 的允许修改文件；可重复；不传由 Context Builder 规划 |
| `--verify-command` | `change` 的显式验证命令；可重复；不传只发现 Python pytest |
| `--max-repairs` | `change` 最多自动修复尝试轮数，0..3 |
| `--human-approved` | 明确确认高风险计划；没有它时高风险计划不运行 Agent |
| `dca session list/show` | 查询持久化 Session/Turn/Approval/checkpoint |
| `dca session recover` | 把 active Turn 标为 `interrupted`，不自动运行 |
| `dca resume` | 仅恢复 `interrupted` + 有效 checkpoint |
| `dca cancel` | 写取消标记；运行中进程轮询，不保证立即终止 |
| `--security-level` | v1 只实现 `L1`；传 `L0` 是用法错误 |
| `--max-steps` | 图递归上限的步数预算（默认 20） |
| `--timeout` | 会话看门狗（默认 1800s）；**不能中断已发出的模型请求** |
| `--approval-timeout` | 单次审批等待（默认 600s），超时视为拒绝 |
| `--read-only` | 禁止写文件与执行命令 |
| `--non-interactive` | 不询问审批；所有 ASK 一律拒绝 |
| `--quiet` | 不打印进度事件，仍打印最终结果 |

退出码：

| 码 | 含义 |
|---|---|
| `0` | 会话 `completed`（即使有工具被拒绝，只要 Agent 正常结束） |
| `2` | 用法/参数错误 |
| `3` | 保留给策略拒绝（当前工具拒绝不会终止会话，通常返回 0） |
| `4` | 会话失败、策略文件损坏、预算/超时耗尽 |
| `130` | 用户取消（Ctrl-C） |

### 5.1 审批

- 交互式 TTY 下，写文件/执行命令会打印完整参数并询问 `y/n/a`；
- `a` = 本会话同工具 + 同 `args_hash` 自动允许（缓存在 Permission 内，模型不可访问）；
- `--non-interactive`、stdin 非 TTY、审批通道异常、超时、Ctrl-C 都**拒绝**；
- 审批事件记录 `approval.requested` / `approval.resolved`；
- 审批参数在执行前重新计算 `args_hash`，不一致会 `approval.mismatch` 并拒绝；
- shell 解释器/明显网络客户端默认不能靠 allowlist 自动放行，`Policy.allow_shell`/
  `allow_network` 默认 false；被拒绝的同一执行操作会留下本会话拒绝指纹。

### 5.2 进度与结果

- 进度事件写到 stderr（`[session]`、`[tool]`、`[approval]`、`[diff]`、`[test]`）；
- 最终消息、文件变更摘要、完整 Diff、测试结果写到 stdout；
- 审计 JSONL 位于 `<workspace>\.dca\sessions\<session-id>\events.jsonl`；
- **审计只保存 Diff 摘要（`diff_chars`），完整 Diff 只在 CLI 输出/内存事件中**，避免把整个文件内容写进日志。

### 5.3 持久化、恢复与取消

```text
<workspace>/.dca/state.db                                  # Session/Turn/Approval + 恢复租约
<workspace>/.dca/sessions/<session-id>/events.jsonl        # 事件审计
<workspace>/.dca/sessions/<session-id>/checkpoints.sqlite  # LangGraph checkpoint
```

- 每次 `dca run` 创建 Session/Turn；输出 Session ID、Turn ID、checkpoint ID；
- `dca session recover <session>` 将崩溃遗留的 active Turn 标为 `interrupted`，
  并把 pending approval 标为 `expired`，**不自动运行**；
- `dca resume <turn>` 只接受 `interrupted`；恢复前验证工作区与 policy hash；
- checkpoint 与事件/审批分离；图停在 `tools` 节点时，只有 pending/expired 审批可证明
  副作用尚未开始才允许重入，并重新走审批；否则拒绝恢复；
- `dca cancel <turn>` 只写取消标记；当前进程的 watcher 轮询后取消审批/命令；
  不中断已发出的模型 HTTP 请求，也不撤销已完成的写入；
- 终态 `completed`/`failed`/`cancelled` 不能再次运行；新任务必须创建新 Turn。

详见 [adr/002-session-persistence.md](adr/002-session-persistence.md)、
[specs/session-turn-lifecycle.md](specs/session-turn-lifecycle.md)、
[specs/recovery-and-cancellation.md](specs/recovery-and-cancellation.md)。

### 5.4 `dca change`：修改与验证闭环

`dca change` 在现有 Session/Agent 之上执行：

1. 只读计划：目标、约束、候选文件、证据、风险、测试、审批；
2. 基线：Git status + 文件哈希 + dirty paths；
3. 受控修改：`edit_file` 只能写 `--allow-file`/计划内文件；脏目标不覆盖；
4. 独立 Diff 审查：范围外、删除、秘密、`shell=True`、`eval/exec` 等阻断；
5. 真实验证：显式 argv、exit code、stdout/stderr 摘要、实测耗时；
6. 有限修复：最多 3 次，重复无进展/无文件变化停止；
7. `ExecutionReport`：计划、变更、Diff、审查、验证、修复、未执行项、风险。

没有验证命令、没有实际变更、验证未执行、范围异常或 agent 失败时，`passed=false`。
CLI 还向 stderr 输出 `[workflow] planning/planned/modifying/reviewing/verifying/repairing/completed|failed|cancelled|waiting_approval` 阶段；`--quiet` 可关闭。
详见 [docs/CODE_CHANGE_WORKFLOW.md](docs/CODE_CHANGE_WORKFLOW.md) 与
[specs/code-change-workflow.md](specs/code-change-workflow.md)。

### 5.5 `dca tui`：交互式终端

```powershell
.\.venv\Scripts\dca.exe tui --cwd . --model openai:deepseek-chat
```

布局：

- 主聊天记录（RichLog，Markdown/长文本/Diff 摘要）；
- 多行 Composer：Enter 提交，Shift+Enter/Ctrl+J 换行；
- 真实执行状态栏：工作区、Session、模型、L1 权限、当前阶段；
- 审批 Modal：Allow/Always/Deny，真实调用现有 `PermissionService`；
- `/diff` Modal：只读显示实际 unified diff；
- `/settings`：持久化模型设置（provider、Base URL、模型、key、参数、timeout）；
- `/allow <path>`：为后续任务明确增加允许写入的文件；
- `/help`、`/status`、`/clear`、`/model`、`/model test`、`/review`、`/permissions`、`/cancel`、`/quit`。

`Ctrl+C` 执行中向真实 Session 发送取消请求；空闲时不会退出。`Ctrl+Q` / `/quit`
在 busy 时拒绝退出。完整说明见 [docs/TUI.md](docs/TUI.md)。

**流式边界**：工具/状态事件实时刷新；TUI 传入回调时通过 LangGraph message stream
接收 provider 的 `AIMessageChunk` 增量，非流式 provider 在 `session.completed`
显示最终文本。真实 provider token 流尚未验证，不伪装成已证明。

### 5.6 模型设置与凭据

`/settings` 打开持久化模型设置：

- 普通配置：`<workspace>\.dca\model-config.json`（TUI 默认，工作区内可写）；
- 库级默认 `default_config_path()`：`%APPDATA%\dca\config.json`；
- API key：Windows Credential Manager，普通配置只保存 `credential_ref`；
- 支持多个 profile；启动优先级 `--model` > persisted active > `DCA_MODEL`；
- 保存后创建真实模型实例，失败保留旧模型；busy 时拒绝切换；
- `/model test` 发起真实网络连接测试；
- 旧明文 `api_key` 配置会被拒绝读取，提示手动迁移。

详见 [docs/MODEL_CONFIG.md](docs/MODEL_CONFIG.md)。

如果工作区 `.dca` 也不可写，TUI 会显示 `config_write_failed` 而不是崩溃；
可退出沙箱/切到完整权限，或显式设置 `DCA_CONFIG_HOME` 到可写目录。
配置文件本身不含凭据；API Key 仍只应在 Windows Credential Manager 中。

### 5.7 DeepSeek Provider

DeepSeek 使用官方 OpenAI-compatible Chat Completions：

- Provider ID：`deepseek`
- Base URL：`https://api.deepseek.com`
- 默认模型：`deepseek-flash`
- 其他官方模型 ID（手输）：`deepseek-v4-pro`
- 环境变量回退：`DEEPSEEK_API_KEY`（不会写入普通配置）

TUI：

```text
/settings   Provider 选 DeepSeek；空 Base URL/Model 会填默认值
/model      打开键盘模型菜单
/model list 查看 profile、provider:model、key 状态
/model test 真实网络连接测试
```

实现固定使用 `ChatOpenAI(..., use_responses_api=False, reasoning_effort="none")`，
即关闭 thinking；本仓库尚未验证 DeepSeek thinking + tool-call 的
`reasoning_content` 回传协议。本机 loopback HTTP 已验证请求构造和响应解析；
真实 DeepSeek 服务/API Key/工具调用未验证。

官方文档：<https://api-docs.deepseek.com/>、
<https://api-docs.deepseek.com/guides/thinking_mode/>。
详见 [docs/MODEL_CONFIG.md](docs/MODEL_CONFIG.md)。

### 5.8 工作区切换

TUI：

```text
/workspace           打开工作区菜单
/workspace <绝对路径> 直接校验并切换
```

不存在的目录不会自动创建；使用菜单的 New folder。切换后，下一次任务使用新的
`WorkspaceService`、`SessionService` 和工具上下文：文件读写、代码库检索、Diff、
验证命令、Agent 工具都指向新根。旧 Session 保留在旧工作区；活动任务期间拒绝切换。

工作区状态保存在 `<workspace>\.dca\workspaces.json`，并镜像到新工作区以便重启恢复。
启动时不会用当前目录覆盖已保存默认值；与启动目录相同的 `--cwd` 仍恢复保存值，
不同目录的 `--cwd` 才显式覆盖。校验实际创建/写入/读取探针文件，不是只检查
`exists()`。Shell 的 `cwd` 也在新根内，但 `ExecutionService` 不是 OS 沙箱，
已批准子进程仍可能访问根外文件。

详见 [docs/WORKSPACE.md](docs/WORKSPACE.md)。

### 5.9 受控多 Agent 协作

TUI：

```text
/allow <file> 指定 Coding 的写入范围
/team <task>  运行受控 Research/Coding/Test/Review 计划
/tasks        显示最近团队任务状态
```

实现：

- `src/dca/multiagent/models.py`：SubTask/依赖/状态/权限
- `src/dca/multiagent/scheduler.py`：有界并发、依赖、超时、取消、有限重试
- `src/dca/multiagent/executor.py`：真实 Session/AgentAdapter 子任务
- `src/dca/multiagent/coordinator.py`：分解、证据验收、冲突/未验证报告
- `src/dca/tui/controller.py` / `app.py`：`/team`、`/tasks`

Research/Review/Test 默认只读；Coding 只能使用显式 `write_paths`。共享工作区写任务
强制串行；没有独立 worktree 时不做并行写入。详见
[docs/MULTI_AGENT.md](docs/MULTI_AGENT.md)。



---

## 6. 命令策略与测试命令

策略文件是 `<workspace>\.dca\policy.toml`（可选）。缺失时使用严格默认：**没有命令被自动允许**。

```toml
[exec]
# 精确 argv 前缀匹配；也可以用字符串（shlex 解析）
allow_commands = [
  ["git", "status"],
  ["git", "diff"],
  ["python", "-m", "pytest", "-q"],
]

[test.commands.unit]
argv = ["python", "-m", "pytest", "-q"]
timeout_s = 600
```

- `run_command` 只接受显式 `argv` 数组，`uses_shell=True` 被拒绝；
- 未命中 `allow_commands` 的命令一律 `ASK`；非交互则拒绝；
- `run_tests` 只能使用策略里已配置的 `command_id`，模型不能自由拼测试命令；
- 模型可见工具固定为：`read_file`、`search`、`codebase`、`edit_file`、`run_command`、`run_tests`；
  `codebase` 提供 map/search/file/tests/context/symbols，所有结果带来源并标记不可信内容。

> **测试命令解析**：`argv[0]` 必须能被 `ExecutionService` 的白名单环境解析。
> 如果未把 `.venv\Scripts` 放进 `PATH`，`python` 可能指向系统解释器而不是项目 venv；
> 建议在策略中使用绝对解释器路径（本次 smoke 使用 `.venv\Scripts\python.exe`）。

受保护路径（文件工具读写都拒绝）：

```text
<workspace>/.git/**
<workspace>/.dca/**
<workspace>/.env, .env.*, *.pem, *.key, id_rsa*
```

---

## 7. 测试与真实验证

第一轮三项闭环的验收证据见 [ACCEPTANCE.md](ACCEPTANCE.md)（执行闭环、权限闭环、可追溯性）。
任务 006 的 Session/Turn、恢复与取消验收见
[ACCEPTANCE_TASK006.md](ACCEPTANCE_TASK006.md)；任务 007 的 A/B/C 代码库能力见
[ACCEPTANCE_TASK007.md](ACCEPTANCE_TASK007.md)；任务 008 的修改/验证闭环见
[ACCEPTANCE_TASK008.md](ACCEPTANCE_TASK008.md)；任务 009 的执行安全/限制见
[ACCEPTANCE_TASK009.md](ACCEPTANCE_TASK009.md)；Task 010 CLI 端到端验收见
[ACCEPTANCE_TASK010.md](ACCEPTANCE_TASK010.md)；Task 011 TUI 验收见
[ACCEPTANCE_TASK011.md](ACCEPTANCE_TASK011.md)；Task 012 模型配置验收见
[ACCEPTANCE_TASK012.md](ACCEPTANCE_TASK012.md)；Task 013 DeepSeek/TUI 模型选择见
[ACCEPTANCE_TASK013.md](ACCEPTANCE_TASK013.md)；Task 014 工作区切换见
[ACCEPTANCE_TASK014.md](ACCEPTANCE_TASK014.md)；多 Agent 协作验收见
[ACCEPTANCE_MULTI_AGENT.md](ACCEPTANCE_MULTI_AGENT.md)；任务状态机与持久化验收见
[ACCEPTANCE_TASK015B.md](ACCEPTANCE_TASK015B.md)；AgentRegistry/ResourceManager 验收见
[ACCEPTANCE_TASK015C.md](ACCEPTANCE_TASK015C.md)；TaskMonitor 验收见
[ACCEPTANCE_TASK015D.md](ACCEPTANCE_TASK015D.md)；Git Worktree 隔离验收见
[ACCEPTANCE_TASK015E.md](ACCEPTANCE_TASK015E.md)。

Agent 部分使用临时工作区 + 脚本化 fake model；命令与测试执行使用真实子进程
（同样在临时工作区内，不触碰真实用户文件、不访问网络）。

```powershell
uv run python -m pytest -q
# 327 passed, exit 0

uv run python -m coverage run --source=src/dca -m pytest -q
uv run python -m coverage report
# TOTAL 85%；permission 97%，workspace 87%，execution 84%

uv run ruff format --check src tests
# exit 0

uv run ruff check src tests
# exit 0

uv run mypy src
# Success: no issues found in 71 source files
```

覆盖的验收场景：

| 验收项 | 测试 |
|---|---|
| CLI 参数验证 / 退出码 | `tests/unit/test_cli_args.py`、`tests/e2e/test_cli.py` |
| Agent Adapter 成功/失败 | `tests/integration/test_agent_adapter.py` |
| DeepAgents 内置工具不可执行 | `tests/integration/test_deepagents_contract.py` |
| 工作区内读取/修改/Diff | `tests/integration/test_session.py` |
| 越界、前缀混淆、保留名、ADS、URL 编码 | `tests/unit/test_workspace.py` |
| 符号链接/junction 越界 | `tests/unit/test_workspace.py`（symlink/junction 测试通过，未 skip） |
| 未批准命令不执行 | `tests/integration/test_session.py` |
| 命令超时/取消/失败退出码 | `tests/unit/test_execution.py` |
| 环境变量白名单 | `tests/unit/test_execution.py` |
| Shell/网络风险门、拒绝指纹、凭据 env/路径 | `tests/unit/test_permission.py` |
| `requires_isolation` fail-closed | `tests/unit/test_execution.py::test_requires_isolation_fails_closed` |
| 敏感路径与 Windows 变体 | `tests/unit/test_workspace.py`、`test_workspace_edges.py` |
| 测试摘要（pytest） | `tests/integration/test_session.py` |
| 代码库地图/检索/上下文 | `tests/unit/test_codebase_*.py`、`tests/unit/test_context_builder.py` |
| A/B/C 能力回归 | `tests/unit/test_codebase_developer_tasks.py` |
| 代码修改/验证闭环 | `tests/unit/test_workflow.py`、`tests/e2e/test_cli.py` |
| Task 010 CLI 端到端验收 | `tests/e2e/test_task010_acceptance.py`、`test_task010_failures.py` |
| Task 011 TUI | `tests/unit/test_tui.py`、`tests/unit/test_tui_events.py` |
| Task 012 模型配置 | `tests/unit/test_model_config.py`、`tests/e2e/test_task012_settings_flow.py` |
| Task 013 DeepSeek | `tests/e2e/test_task013_deepseek_local.py`、`tests/unit/test_model_config.py` |
| Task 014 工作区 | `tests/unit/test_workspace_state.py`、`tests/unit/test_tui.py` |
| 代码库检索评测（10 任务） | `evals/run_codebase_eval.py`、`evals/results/codebase_retrieval.json` |
| 审计打码/完整 Diff 不入日志 | `tests/unit/test_events.py`、`test_session.py` |
| Shell 越权边界（证明无 OS 隔离） | `tests/unit/test_execution.py::test_shell_is_not_an_os_sandbox` |
| 架构 import 方向 | `tests/architecture/test_imports.py` |

无 skip；测试环境为 Windows，symlink/junction 越界测试实际执行。

### 7.1 框架契约（A1/A2）

- `create_deep_agent` 在 `deepagents 0.7.32` 上可构建并执行；
- `HarnessProfile.excluded_tools` 只影响模型可见工具，**不是安全边界**：编译后的工具节点仍保留内置工具入口；
- 因此 Adapter 额外用自定义 `FilesystemMiddleware` 移除内置工具，并在构建时检查工具节点的工具集合与实现对象；
- 检查失败时 `InternalError`，拒绝启动（fail closed）。

### 7.2 真实模型 smoke（2026-10-28，手工）

- 模型：`--model openai:deepseek-chat`，经 DeepAgents `init_chat_model` 解析；
- 端点：`OPENAI_BASE_URL=https://api.deepseek.com/v1`（OpenAI-compatible），
  需要 `uv sync --all-groups --extra openai`；
- 任务：在临时工作区修复 `calculator.py` 的 `add` 减法 bug，并运行 `unit` 测试；
- 结果：会话 `s-06269ffd708b`，退出码 `0`；`edit_file` 生成 1 行 Diff；
  `run_tests` 解析到 `exit=0 passed=1 failed=0`；
- 审批：当前验证终端不是 TTY，使用受控的内存审批处理器允许了本次 demo 的写/测试；
  这不等于验证了交互式 `y/n/a` UI；
- 该 smoke 不纳入自动测试套件，不保存 API key；临时 demo 工作区已清理。

---

## 8. 代码结构

```text
src/dca/
├── __main__.py              # python -m dca
├── cli/                     # 参数、渲染、终端审批
├── tui/                     # Textual App、Controller、审批 Modal、Diff
├── session/                 # 生命周期、状态、终态事件
├── agent/                   # DeepAgents 适配、工具节点校验
├── tools/                   # 6 个工具 + codebase 索引/搜索/上下文
├── workflow/                # 计划、ChangeSet、Diff 审查、验证、修复、报告
├── services/
│   ├── workspace.py         # 路径边界、读、原子写、搜索、Diff
│   ├── execution.py         # argv 进程、超时、取消、Job Object/taskkill
│   ├── permission.py        # allow/deny/ask/error、审批、args_hash、缓存
│   └── policy.py            # .dca/policy.toml
├── events/                  # 事件总线、JSONL、打码
├── persistence/             # SQLite Session/Turn/Approval、checkpoint、恢复租约
└── (tests/ 覆盖 unit/integration/e2e/architecture)
```

依赖方向遵循 `ARCHITECTURE.md` R1–R6：CLI 只调用 Session；Agent Adapter 不直接读写文件/起进程；Workspace/Execution 不做 allow/deny；EventSystem 不反向调用业务模块。Persistence 不反向调用业务模块。

**有意偏离**：审批没有实现成 LangGraph guard 节点，而是在 Tool Layer 执行前同步询问 ApprovalService。副作用发生在审批之后；恢复时使用同一原则重新检查权限和审批，不依赖历史 checkpoint 自动批准。

---

## 9. 已实现 / 未实现

### 已实现

- CLI `run` / `doctor` / `--version`，参数校验与退出码；
- DeepAgents Adapter + fake model 可测试性；
- 工作区路径解析、越界/符号链接拒绝、受保护路径；
- 原子写、`expected_sha256` 乐观锁、CRLF 保留、Diff；
- 文件读取（行号、截断、二进制检测、编码降级）；
- search：list / glob / grep；
- 代码库地图、文本/正则检索、文本符号/调用点、上下文组装与预算；
- 代码修改工作流：只读计划、ChangeSet 范围、脏文件保护、实际 Diff 审查、
  真实验证、最多 3 次修复、结构化验收报告；
- `codebase` 工具：map/search/file/tests/context/symbols，带路径/行号/来源/stale；
- 命令执行：argv-only、cwd 边界、超时、取消、输出截断、环境白名单、Job Object/taskkill；
- 审批：允许/拒绝/超时/取消/通道异常/参数篡改；
- Session/Turn/Approval SQLite 持久化、幂等 request ID、Turn 租约；
- LangGraph SQLite checkpoint、显式 `resume`、审批等待中进程被杀后的安全重入与重新审批；
- `dca session list/show/recover`、`dca resume`、`dca cancel`；
- 事件 ID / session_id / turn_id、审批 ID、checkpoint 引用；
- JSONL 审计、密钥打码、完整 Diff 不入审计；
- 327 个测试、覆盖率 85%。

### 未实现（明确边界）

| 项 | 现状/原因 |
|---|---|
| LangGraph guard 节点 / `interrupt()` | 未使用；同步审批已在 Tool Layer 收口 |
| workflow 级断点续跑 | 未实现；只有 Session/Turn checkpoint/resume，不自动重放外部测试命令 |
| 终态 Turn 重跑 | 不支持；必须创建新 Turn |
| 跨进程即时 SIGKILL | `dca cancel` 只写标记，进程内 watcher 轮询 |
| OS 级进程存活探测 | 未实现；`runner_pid` 不是安全证明 |
| L0 安全等级 | 未实现；只接受 L1 |
| OS 文件/网络隔离 | 未实现，且文档/UI 明确声明；`requires_isolation` 无后端时 fail-closed |
| MCP / 自定义工具权限元数据 | 未接入 MCP；未来新增工具必须走同一 Permission |
| `apply_patch` / 删除工具 | 未实现；只有 `edit_file` |
| 流式 token 输出 | 条件实现：TUI 通过 LangGraph message stream 接收 `AIMessageChunk`；真实 provider 未验证 |
| 模型请求自动重试 | 未实现 |
| 多 Agent / 子 Agent | 未实现；GP subagent 被禁用 |
| 审批中的完整 Diff 预览 | 未实现；显示路径/模式/长度，执行后显示 Diff |
| 非 pytest 测试解析 | 未实现；只用 pytest 文本解析，失败则 `parser=raw` |
| `search` 跟随符号链接 | 默认不跟随 |
| JSON 输出 / 机器可读事件流 | 未实现 |
| exactly-once 执行 | 未实现；SQLite/租约只能防重复恢复，不能证明外部副作用次数 |

---

## 10. 已知风险与限制

1. **审批不是沙箱**：测试证明已批准子进程可写工作区外文件；网络也未隔离。
2. **路径检查存在 TOCTOU 窗口**：`resolve()` 与实际 `open()` 之间，符号链接可能被替换；MVP 不做 OS 级锁定。
3. **进程树终止是 best-effort**：Job Object 失败时降级为 `taskkill /T /F`；若仍失败会记录 `proc.tree_kill_degraded`，但不保证孙进程全部消失。
4. **会话超时不能中断已发出的模型调用**：看门狗只能取消待审批/运行中的命令；模型请求返回后才判定超时。
5. **审批缓存**：用户选择 `a` 后，同工具 + 同 `args_hash` 不再询问；若模型重复相同参数，可能重复写同一文件。
6. **审计输出**：工具 stdout/stderr 以 8 KiB 块入审计，密钥打码是启发式；不能保证覆盖所有秘密格式。
7. **审计日志权限**：日志文件继承工作区 ACL，未额外收紧为“仅当前用户可读”；敏感工作区应自行限制目录权限。
8. **真实模型覆盖有限**：只做了一次 DeepSeek smoke（`deepseek-chat`，OpenAI-compatible base URL）；Anthropic/OpenAI 等未验证，模型名/API key 配置属用户环境。
9. **自定义 `BaseChatModel`**：必须暴露 `_get_ls_params().ls_provider` 与 `model_name`，否则 Adapter 无法保证内置工具被排除，会拒绝启动。
10. **持久化文件包含敏感内容**：`state.db` 有任务文本/审批摘要，checkpoint 可能包含模型消息；它们位于 `.dca`，应按敏感数据保护目录权限。
11. **checkpoint 版本严格**：升级 `langgraph-checkpoint` / `langgraph-checkpoint-sqlite` 后旧 Turn 可能拒绝恢复；需要迁移或新建 Session。
12. **崩溃窗口**：进程在工具完成后、事件/终态落盘前被杀时，只能恢复诊断信息；不会自动重放不确定的外部副作用。
14. **shell/network 风险门是启发式**：只有直接可执行名会被识别；`python -c`/脚本/未知客户端可绕过分类，仍依赖审批。
15. **拒绝指纹只在当前进程内**：重启 Session 后不会保留；不跨进程/持久化，不能替代服务端审批策略。
16. **README/文档与代码同步**：本 README 描述的是当前 0.2.0 内核；未实现项不会伪装成已实现。

---

## 11. 开发与贡献

- 开发环境、命令、提交前检查：`DEVELOPMENT.md`
- 测试策略、fake model、验收与结果记录：`TESTING.md`
- 模块边界与 R1–R6：`ARCHITECTURE.md`
- 安全等级、审批、路径/命令边界：`SECURITY.md`
- 执行安全、威胁模型与隔离限制：`specs/security-execution.md`
- 执行闭环与工具契约：`specs/agent-execution-loop.md`、`specs/workspace-and-tools.md`
- 代码库地图/检索/上下文：`docs/CODEBASE-UNDERSTANDING.md`、
  `specs/codebase-indexing.md`、`specs/code-search.md`、`specs/context-builder.md`
- 代码修改/验证工作流：`docs/CODE_CHANGE_WORKFLOW.md`、
  `specs/code-change-workflow.md`
- 交互式 TUI：`docs/TUI.md`
- 模型配置与 Windows 凭据：`docs/MODEL_CONFIG.md`
- 工作区选择/切换：`docs/WORKSPACE.md`
- 多 Agent 协作：`docs/MULTI_AGENT.md`
- 任务状态机/持久化：`docs/TASK_STATE.md`
- AgentRegistry/ResourceManager：`docs/TASK015C_ARCHITECTURE.md`
- TaskMonitor/资源可观测性：`docs/TASK015D_ARCHITECTURE.md`
- Git Worktree 隔离：`docs/TASK015E_ARCHITECTURE.md`
- 评测：`evals/run_codebase_eval.py`、`evals/results/codebase_retrieval.json`

本仓库当前是 Git 仓库；工作区的未提交改动需按 PR 流程评审。所有生成文件均在
`E:\deepagents-coding-agent` 下。

未经进一步指示，不扩展为多 Agent 平台。
