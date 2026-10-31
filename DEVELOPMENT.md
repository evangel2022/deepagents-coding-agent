# DEVELOPMENT · 开发环境、流程与规范

- 版本：v1.2（**已实现内核+生命周期持久化**，2026-10-28 实测）
- 适用：所有贡献者
- 关联：`README.md`、`AGENTS.md`、`TESTING.md`、`ARCHITECTURE.md`、`adr/002-session-persistence.md`

---

## 0. 实现状态（2026-10-28）

仓库已从“只有设计文档”进入“可运行内核”：

- 代码：`src/dca/`（CLI、Textual TUI、Session/Turn、Agent Adapter、Tools、Workspace/Execution/Permission、Events、Persistence）
- 测试：`tests/`，327 passed，覆盖率 85%
- 依赖：`deepagents 0.7.32`、`langgraph 1.2.18`、`langchain 1.4.7`、
  `langgraph-checkpoint-sqlite 3.1.2`、`textual 8.2.8`（含 Rich 15.0.0）
- Python：`.python-version` 固定 `3.12.13`；本机系统 Python 3.14.4 未用于本项目 venv
- 真实模型调用：已做一次 DeepSeek `deepseek-chat` smoke（2026-10-28，手工；见 README §7.2）；
  自动化测试仍使用脚本化 fake model，其他 provider 未验证
- 已实现：Session/Turn/Approval SQLite、JSONL 事件、LangGraph checkpoint、显式 resume、
  跨进程取消标记、代码库地图/检索/上下文与 `codebase` 工具
- 未实现：guard 图节点、L0、OS/网络隔离、`apply_patch`、真实 provider token 流、真实模型自动化 e2e

> 本文件其余章节仍是开发规范与设计基线；与实现不一致之处以本节和 `README.md` 为准。

---

## 1. 目的

让任何人都能在**新机器上 30 分钟内**跑通开发环境，并知道：

- 用什么 Python 版本、什么工具；
- 代码放哪、怎么分层；
- 提交前必须过哪些检查；
- 出错时去哪看。

---

**适用范围**：开发环境搭建、工具链与依赖策略、目录布局、编码规范、提交与 PR 流程、调试入口。
**不适用**：生产部署与发布（后续文档）、安全策略细节（见 `SECURITY.md`）。

---
## 2. 本机已核实的环境（2026-10-28 实测）

> 这些是**观察到的本机事实**，不是"项目要求"。项目要求见 §3。

| 工具 | 版本 | 状态 |
|---|---|---|
| Windows | 10 Enterprise 26H2 / Build 26300 / x64 | ✅ |
| Python（系统） | **3.14.4** | ✅ 已装；未用于项目 venv |
| Python（项目 venv） | **3.12.13** | ✅ `.python-version` 固定 |
| uv | **0.12.3** | ✅ 已装（包管理器） |
| pytest | **9.1.1** | ✅ 项目依赖 |
| pytest-asyncio | **1.4.0** | ✅ 项目依赖 |
| pydantic | **2.14.1**（由依赖解析） | ✅ |
| ruff | **0.15.22**（venv） | ✅ |
| mypy | **2.4.0**（venv） | ✅ |
| coverage | **7.17.0**（venv） | ✅ |
| git | 2.52.0.windows.1 | ✅；当前目录是 Git 仓库 |
| Node / pnpm | v24.15.0 / 12.9.1 | ✅（本项目暂不需要） |
| **deepagents** | **0.7.32** | ✅ 已安装（PyPI 元数据支持 Python 3.11–3.14） |
| **langgraph** | **1.2.18** | ✅ 已安装 |
| **langgraph-checkpoint-sqlite** | **3.1.2** | ✅ 已安装 |

> 2026-10-28 已用 `uv sync --all-groups` 安装依赖，并运行 `uv run dca doctor`。
> 早期设计文档中“deepagents/langgraph 未安装”的记录已被本节取代。

---

## 3. 工具链决策

### 3.1 Python 版本

| 项 | 决策 |
|---|---|
| 目标 | 以框架实际支持为准，安装验证后固定 |
| 现状 | 项目 `.python-version` = **3.12.13**；`requires-python >=3.11,<4` |
| 依据 | `deepagents 0.7.32` PyPI 元数据支持 3.11–3.14；实际只测试 3.12.13 |
| 若需换版本 | 修改 `.python-version` 与 `requires-python`，重新 `uv sync` 并跑全量测试 |

### 3.2 包管理：uv

| 项 | 决策 |
|---|---|
| 包管理 | `uv`（已装，且有 lock 能力） |
| 依赖锁定 | 提交 `uv.lock` |
| 虚拟环境 | `.venv/`（git 忽略） |
| 安装 | `uv sync`（实现后提供确切命令） |

### 3.3 质量工具

| 用途 | 工具 | 理由 |
|---|---|---|
| Lint + format | **ruff**（`ruff check` + `ruff format`） | 一个工具两件事，已装 |
| 类型检查 | **mypy**（strict 子集） | 已装；`pyright` 未装，不引入 |
| 测试 | **pytest** + `pytest-asyncio` | 已装 |
| 覆盖率 | **coverage.py** | 已装（不用 `pytest-cov`，未装） |

**不采用**：`black`（与 ruff format 冲突）、`pyright`（未装且与 mypy 重复）。

### 3.4 依赖策略

| 规则 | 说明 |
|---|---|
| 最小化 | 只加"必须有"的依赖；能用标准库就不加 |
| 禁止 | 禁止 eval/exec 型依赖、来源不明的包 |
| 审查 | 新增依赖需在 PR 说明理由 + 许可证 + 是否执行代码 |
| 版本 | 生产依赖用 `>=x,<y` 区间；开发依赖可放宽 |

---

## 4. 仓库布局（已建立）

```
E:\deepagents-coding-agent\
├── pyproject.toml / uv.lock / .python-version
├── README.md
├── AGENTS.md / ARCHITECTURE.md / SECURITY.md / DEVELOPMENT.md / TESTING.md
├── adr/                      # 架构决策记录
├── specs/                    # 行为规格
├── src/dca/
│   ├── __main__.py           # python -m dca
│   ├── cli/                  # 参数解析、渲染、终端审批
│   ├── session/              # 生命周期、状态机
│   ├── agent/                # DeepAgents/LangGraph 适配
│   ├── tools/                # 6 个模型工具 + codebase 子模块
│   ├── workflow/             # 计划/范围/Diff 审查/验证/有限修复/报告
│   ├── tui/                  # Textual App/Controller/审批/Diff/模型菜单/工作区菜单
│   ├── model_config.py       # provider×profile、Windows credential、模型工厂
│   ├── workspace_state.py    # 工作区校验、切换、最近列表持久化
│   ├── services/
│   │   ├── workspace.py      # 路径/读/写/Diff
│   │   ├── execution.py      # 进程/超时/取消
│   │   ├── permission.py     # 策略/审批
│   │   └── policy.py         # .dca/policy.toml
│   ├── events/               # 事件定义、总线、渲染、JSONL
│   └── persistence/          # SQLite Session/Turn/Approval、checkpoint、租约
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── e2e/
│   ├── architecture/
│   └── fixtures/mini_repo/   # 代码库理解测试仓库
└── evals/                    # 10 个代码检索评测任务 + 实际结果
```

**分层依赖**（与 `ARCHITECTURE.md` §4 一致，实现时用 import 方向检查）：

```
cli → session → agent → tools → services → (OS)
                        ↘ events ↗（单向发布）
              session → persistence（SQLite/checkpoint）
```

---

## 5. 编码规范

### 5.1 通用

| 规则 | 说明 |
|---|---|
| 类型注解 | 所有公共函数必须有完整注解；mypy 必须通过 |
| 禁止 `print` | 业务代码不得 `print`；输出走事件系统（CLI 层除外） |
| 禁止裸 `except:` | 必须捕获具体异常并映射到错误模型 |
| 禁止 `shell=True` | 见 `SECURITY.md` §7.1（唯一例外需显式标注 + 审批） |
| 禁止在工具里拼路径 | 必须走 `WorkspaceService.resolve()` |
| 时间 | 统一 UTC ISO-8601 带毫秒 |
| ID | `session_id` / `turn_id` / `tool_call_id` 均为不透明字符串，禁止从中解析语义 |

### 5.2 错误模型

```python
class DcaError(Exception): ...
class UsageError(DcaError): ...          # 退出码 2
class PolicyDenied(DcaError): ...        # 退出码 3
class ExecutionError(DcaError): ...      # 退出码 4
class InternalError(DcaError): ...       # 退出码 4（含 trace id）
```

规则：

- 错误必须携带**结构化字段**（`error_type`、`retriable`、`detail`）；
- 面向用户的文案与面向日志的栈**分离**；
- **不得**把异常静默吞掉（至少发一条 `*.failed` 事件）。

### 5.3 日志

| 层 | 去处 |
|---|---|
| 用户可见 | 事件流（stdout） |
| 审计 | `.dca/sessions/<id>/events.jsonl` |
| 调试 | `.dca/logs/debug.log`（`--debug` 时） |

**禁止**在日志中写明文密钥（见 `SECURITY.md` §9）。

---

## 6. 本地开发循环

### 6.1 首次搭建

```powershell
cd E:\deepagents-coding-agent
uv sync --all-groups
uv run dca doctor
uv run dca --version
```

> `uv sync` 已实际执行；`uv run dca doctor` 退出码 0（模型未配置显示为 warn）。

### 6.2 日常

```powershell
uv run ruff format .
uv run ruff check .
uv run mypy src
uv run python -m pytest tests/unit -q
```

### 6.3 提交前检查（必须全部通过）

| 检查 | 命令 | 失败即阻断 |
|---|---|---|
| 格式 | `uv run ruff format --check src tests` | ✅ |
| Lint | `uv run ruff check src tests` | ✅ |
| 类型 | `uv run mypy src` | ✅ |
| 单测 | `uv run python -m pytest tests/unit -q` | ✅ |
| 集成 | `uv run python -m pytest tests/integration -q` | ✅（可标 slow） |
| E2E | `uv run python -m pytest tests/e2e -q` | ✅ |
| 架构依赖 | `uv run python -m pytest tests/architecture -q` | ✅ |

---

## 7. 架构约束的自动化检查（已实现）

> 光靠评审不够，必须由 CI 强制。

| 约束 | 检查方式 |
|---|---|
| R1 只有 tools 能 import services | `tests/architecture/test_imports.py`：`src/dca/agent` 不得 import `services.workspace/execution` |
| R2 权限判定只在 Permission | 人工评审 + 工具层只调用 `PermissionService.evaluate` |
| R6 CLI 不碰 services | `tests/architecture/test_imports.py`：`src/dca/cli` 不得 import Workspace/Execution |
| 禁止 `shell=True` | `tests/architecture/test_imports.py` AST 扫描 |
| 禁止业务 `print` | `tests/architecture/test_imports.py` AST 扫描（CLI 除外） |

**建议**：在 `tests/architecture/test_imports.py` 里用 `ast` 扫描实现（无需额外依赖）。

---

## 8. 分支与提交

| 项 | 规范 |
|---|---|
| 分支 | `feat/<short>`、`fix/<short>`、`docs/<short>`、`chore/<short>` |
| 提交信息 | `<type>(<scope>): <subject>`；body 说明"为什么" |
| PR | 必须包含：变更摘要、测试命令与结果、影响的安全边界、文档更新 |
| 禁止 | 直接 push 到 `main`；提交 `.venv/`、`.dca/`、`events.jsonl` |

### 8.1 PR 模板要点（与 `AGENTS.md` §7 对齐）

```
## 变更
## 测试（命令 + 退出码 + 摘要）
## 安全影响（是否触及路径/命令/审批/日志）
## 文档更新
## 未验证项
```

---

## 9. 调试

| 症状 | 看哪里 |
|---|---|
| 任务卡住 | `events.jsonl` 最后一条事件；`dca session show <id>` 的 Turn 状态 |
| 进程崩溃后状态 | `.dca/state.db` 的 turns；先 `dca session recover <id>` |
| 恢复失败 | checkpoint 是否存在/版本；`next` 是否停在 tools；错误类型 |
| 模型不调工具 | `step.started` 的 `tool_calls` 是否为空；工具是否可见 |
| 路径被拒 | `tool.denied` 的 `resolved_path` 与 `reason` |
| 命令没输出 | `tool.exec.stdout` 是否为空；`truncated` |
| 取消无效 | 是否有 `turn.cancelled` / `tool.exec.cancelled`；`tree_kill_degraded` |
| 无法恢复 | checkpoint 是否存在；版本是否匹配；policy hash 是否变化 |

### 9.1 `doctor`（已实现）

检查项：Python 版本、依赖完整性、工作区可读、`.dca/` 可写、Job Object 可用性（Windows）、
当前安全等级与未启用的隔离。模型未配置显示为 `warn`，不阻断 `doctor` 退出码。

---

## 10. 依赖升级流程

1. 在单独分支升级；2. 跑全量测试；3. 跑 `evals/` 回归；4. 检查框架契约测试（见 `TESTING.md` §6）；
5. 若涉及 LangGraph/DeepAgents，需更新 `adr/001` §7 的假设状态。

**触发退出条件**：见 `adr/001` §8.3（E-3）。

---

## 11. 发布（后续）

不在 v1 范围。预留：`uv build` → 单文件可执行（PyInstaller 或 shiv，〔待验证〕）。

---

## 12. 未决问题

| 编号 | 问题 | 现状 |
|---|---|---|
| D1 | Python 版本最终固定为哪个 | **已定：3.12.13**（`.python-version`） |
| D2 | 是否需要 `pytest-cov` | 不使用；用 `coverage run`（已实测） |
| D3 | 单文件打包方案 | 未实现 |
| D4 | 是否引入 `import-linter` | 不引入；`tests/architecture` 用 AST 实现 |
