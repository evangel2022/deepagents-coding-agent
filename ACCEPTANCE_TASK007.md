# 任务 007 能力验收 · A/B/C

- 日期：2026-10-28
- 仓库：`E:\deepagents-coding-agent`
- 工具版本：`dca 0.2.0`，DeepAgents `0.7.32`，LangGraph `1.2.18`
- 方法：使用真实 `codebase` 工具/索引扫描本仓库，并对源文件逐行复核。
  **没有可用的真实模型 API key**，所以这是“工具链 + 人工复核”的验收；
  不是声称一个未经测试的 LLM 能自主完成这三题。

---

## A. 定位实现：CLI 启动入口 → 创建 Agent

### 结论

**通过（工具链）。** 能返回真实文件、符号、直接调用链和可复核行号。

### 实际链路

| 顺序 | 文件:行 | 符号/动作 | 关系 |
|---|---|---|---|
| 1 | `pyproject.toml:23-24` | `[project.scripts] dca = "dca.cli.main:main"` | 包入口声明 |
| 2 | `src/dca/__main__.py:3-6` | `from dca.cli.main import main` → `main()` | `python -m dca` 入口 |
| 3 | `src/dca/cli/main.py:140` | `def main(...)` | CLI 主入口 |
| 4 | `src/dca/cli/main.py:150-151` | `if args.command == "run": return _cmd_run(...)` | 命令分派 |
| 5 | `src/dca/cli/main.py:170` | `def _cmd_run(...)` | 运行命令实现 |
| 6 | `src/dca/cli/main.py:234` | `TaskSessionManager().run(config)` | 进入 Session |
| 7 | `src/dca/session/manager.py:203-204` | `class TaskSessionManager` / `def run` | 生命周期入口 |
| 8 | `src/dca/session/manager.py:426` | `tools = build_tools(context)` | 构建工具集 |
| 9 | `src/dca/session/manager.py:427-431` | `adapter = AgentAdapter(...)` | 创建 Adapter |
| 10 | `src/dca/session/manager.py:452` | `run = adapter.run(...)` | 启动 Agent |
| 11 | `src/dca/agent/adapter.py:102` | `AgentAdapter.__init__` | Adapter 构造 |
| 12 | `src/dca/agent/adapter.py:166-182` | `_build(...)` → `create_deep_agent(...)` | 真正创建 LangGraph Agent |
| 13 | `src/dca/agent/adapter.py:269` | `self._graph.invoke(...)` | 执行图 |

### 调用关系核实

这是**真实直接调用链**，不是仅同名文件：

```text
dca.cli.main:main
  -> _cmd_run
  -> TaskSessionManager.run
  -> build_tools
  -> AgentAdapter(...)
  -> AgentAdapter._build
  -> create_deep_agent
  -> AgentAdapter.run
  -> graph.invoke
```

`_cmd_resume` 也在 `main.py:279` 调用 `TaskSessionManager.run`，但恢复路径不同；
A 的“启动”主路径是 `_cmd_run`。

### 可复核位置

- `pyproject.toml:23-24`
- `src/dca/__main__.py:3-6`
- `src/dca/cli/main.py:140-167, 170, 234`
- `src/dca/session/manager.py:203-204, 426-431, 452`
- `src/dca/agent/adapter.py:102, 166-182, 269`

---

## B. 追踪调用链：工具注册、调用、结果返回

### 结论

**通过，但必须区分“直接调用 / 框架调度 / 仅引用”。**

### 1. 注册位置（直接构建）

| 位置 | 内容 |
|---|---|
| `src/dca/tools/registry.py:64` | `def build_tools(ctx)` |
| `registry.py:69` | `@tool("read_file")` |
| `registry.py:95` | `@tool("search")` |
| `registry.py:144` | `@tool("codebase")` |
| `registry.py:459` | `return [read_file, search, codebase_tool, edit_file, run_command, run_tests]` |
| `src/dca/session/manager.py:426` | 生产代码中唯一 `build_tools(context)` 调用 |
| `src/dca/agent/adapter.py:176-181` | 把工具列表传给 `create_deep_agent(tools=...)` |

### 2. 调用位置（框架调度，不是直接函数调用）

实际检查编译图：

```text
graph.nodes["tools"] -> langgraph.pregel._read.PregelNode
graph.nodes["tools"].bound -> langgraph.prebuilt.tool_node.ToolNode
ToolNode.tools_by_name -> codebase/read_file/search/edit_file/run_command/run_tests
```

本机安装源码：

- `.venv/Lib/site-packages/langgraph/prebuilt/tool_node.py:1031`：`ToolNode._run_one`
- 同文件 `:930`：`_execute_tool_sync`
- 同文件 `:966`：`response = tool.invoke(call_args, config)`
- 同文件 `:1191`：存在 `_arun_one` 异步路径

实际运行时 `ToolNode._func` 的 `inspect.iscoroutinefunction` 为 **False**；
`AgentAdapter` 使用 `graph.invoke(...)`（`adapter.py:269`），不是 `ainvoke`。
因此当前生产路径是：

```text
模型 tool_call
  -> LangGraph ToolNode（同步 _run_one / _execute_tool_sync）
  -> tool.invoke
  -> DCA 工具函数（如 codebase_tool）
  -> 返回 dict
  -> ToolNode 包装为 ToolMessage
  -> 下一轮 model
```

这不是应用层 `asyncio.create_task` 或后台队列调度；`ToolNode._arun_one` 存在但当前
未使用。把“存在 `_arun_one`”说成“工具是异步调度”是错的。

### 3. 结果返回位置

- DCA 工具函数内部的 `_finish(...)`：`registry.py:471-483`；
  - 发出 `tool.completed` 事件；
  - `return result`（dict）；
- `ToolNode._execute_tool_sync` 把工具返回包装为 `ToolMessage`；
- 下一轮模型收到该消息；
- 集成测试 `test_codebase_tool_dispatches_through_deepagents` 用真实
  DeepAgents 图执行 `codebase(op="map")`，断言最终消息与 `result.tool_calls == ("codebase",)`。

### 4. 仅存在引用关系的例子

- `src/dca/tools/__init__.py:3` 只是 re-export `build_tools`，不是调用；
- 测试文件中的 `from dca.tools import build_tools` 是测试调用，不是生产调用；
- `README/ADR/specs` 中 `create_deep_agent` 是文档引用，不是调用；
- `src/dca/agent/adapter.py:24` 是 import；真正调用只在 `:176`。

---

## C. 为修改做准备：给 `CodebaseService.context` 增加参数校验

### 结论

**基本通过。** 相关实现、生产调用方、类型和测试均能定位；但也暴露了初始
Context Builder 排序偏向命中次数高的脚本/文档的问题，已在验收中修正。

### 1. 实现

| 位置 | 内容 |
|---|---|
| `src/dca/tools/codebase/service.py:204` | `CodebaseService.context(...)` |
| `src/dca/tools/codebase/service.py:213` | `index = self.get_index()` |
| `src/dca/tools/codebase/context.py:73` | `class ContextBuilder` |
| `src/dca/tools/codebase/context.py:87` | `ContextBuilder.build(...)` |
| `src/dca/tools/codebase/context.py:98-101` | **现有校验**：`budget_chars` 500..100000，`max_files` 1..50 |

**重要事实**：当前校验实际在 `ContextBuilder.build`，`CodebaseService.context`
只是委托，没有自己的参数校验。若要求在 service 边界新增校验，应修改
`service.py:204-219`，并避免与 builder 的校验重复/不一致。

### 2. 生产调用方

只有一处生产调用：

- `src/dca/tools/registry.py:238-244`
  `elif op == "context": payload = codebase.context(...)`

没有异步调度；这是同步 `codebase_tool` 内的直接调用。

测试/评测中的直接调用：

- `tests/unit/test_context_builder.py`
- `tests/unit/test_codebase_tool.py`
- `evals/run_codebase_eval.py`

### 3. 相关类型

| 类型 | 位置 |
|---|---|
| `CodebaseIndex` | `src/dca/tools/codebase/models.py:94` |
| `SearchResult` | `models.py:218` |
| `ContextSnippet` | `models.py:307` |
| `ContextFile` | `models.py:335` |
| `ContextExclusion` | `models.py:357` |
| `ContextBudget` | `models.py:367` |
| `ContextBundle` | `models.py:383` |

### 4. 需要检查/新增的测试

现有：

- `tests/unit/test_context_builder.py`
  - 来源、测试、指令、预算
  - 确定性、去重
  - 预算耗尽
  - stale
  - 不可信指令标记
- `tests/unit/test_codebase_tool.py`
  - `codebase` 工具 map/search/file/context
  - 工具节点集成
- `evals/run_codebase_eval.py`
  - 10 个检索任务的预算/证据指标

增加 service 级参数校验时，至少新增：

1. `budget_chars < 500` / `> 100000` 在 service 边界抛 `WorkspaceError`；
2. `max_files < 1` / `> 50`；
3. 工具路径 `op=context` 返回结构化错误而不是崩溃；
4. 校验顺序/错误类型与 `ContextBuilder` 一致，避免重复错误信息；
5. 不改变已有预算行为（仍不超过 limit，`excluded` 有原因）。

### 5. 实际 `codebase` context 结果（9000 字符预算）

运行结果包含：

```text
src/dca/tools/codebase/service.py      (实现)
src/dca/tools/codebase/context.py      (校验/预算实现)
src/dca/tools/registry.py              (生产调用方)
src/dca/tools/codebase/models.py       (相关类型)
tests/unit/test_context_builder.py     (相关测试)
tests/unit/test_codebase_index.py      (相关但非目标测试，噪声)
AGENTS.md                              (项目指令)
```

初版排序曾把 `evals/run_codebase_eval.py` 排到第一；验收中已调整
`src/dca` 路径权重、降低 `evals`/文档权重、增加相关测试和 `models/types/schemas`
类型候选。当前结果仍可能带入非目标测试，但实现/调用方/类型/目标测试均出现。

---

## 实际执行

```text
uv run python -m pytest -q
165 passed, 0 skipped, exit 0

uv run python -m coverage run --source=src/dca -m pytest -q
165 passed, exit 0
uv run python -m coverage report --format=total
86

uv run ruff format --check src tests evals
exit 0
uv run ruff check src tests evals
exit 0
uv run mypy src
Success: no issues found in 39 source files

uv run python evals/run_codebase_eval.py
10 个任务；目标文件命中率 1.0；证据召回率 1.0；
无关片段比例 0.5667；预算超限率 0；错误率 0；敏感项拒绝率 1.0；
平均 34.71 ms（本机）
```

## 结论与限制

**具备实际开发价值的部分：**

- 能定位真实入口、Adapter 和 Agent 创建点，不靠猜文件名；
- 能区分直接调用、LangGraph 同步调度、仅 import/文档引用；
- 能为修改准备实现、生产调用方、类型、相关测试和预算证据；
- 所有结果带路径/行号/stale 信息。

**尚不能宣称：**

- 没有真实模型 key，A/B/C 不是 LLM 自主完成，而是工具链 + 人工复核；
- 文本符号不是 AST，不能证明动态调用/继承/类型关系；
- 初版 Context Builder 需要路径权重和测试/类型召回修正，仍会带入部分无关测试；
- 没有 Tree-sitter、向量检索或增量索引；
- 评测无关片段比例 0.5667 偏高（真实结果）；
- 没有 OS 沙箱；Codebase 工具只是只读工作区工具。

## 下一阶段建议

1. 增加真实模型 A/B/C 回归（需要 key；记录模型、提示词、工具序列、答案）。
2. 给 Context Builder 增加“目标符号路径链路”优先级和测试名称精确匹配。
3. 评估 Tree-sitter 以补 import/调用边，但不要把文本匹配冒充已验证调用图。
4. 对新增/删除文件做增量失效检测。
5. 把 A/B/C 变成固定评测集，记录真实模型和工具链两种结果，分开报告。
