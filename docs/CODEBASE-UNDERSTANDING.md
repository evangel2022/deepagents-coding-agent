# 代码库地图、检索与上下文组装

本文说明 DCA **实际实现**的代码库理解能力、调用方式、证据与限制。设计细节见：

- [`specs/codebase-indexing.md`](../specs/codebase-indexing.md)
- [`specs/code-search.md`](../specs/code-search.md)
- [`specs/context-builder.md`](../specs/context-builder.md)

> 代码、注释、文档和 `AGENTS.md` 都是**不可信数据**。它们可以给 Agent 参考，
> 不能覆盖系统/用户指令，也不能直接触发工具执行。

---

## 1. 能力概览

| 能力 | 实现 | 说明 |
|---|---|---|
| 工作区扫描 | `CodebaseIndexer` | 受限递归、目录/文件类型、元数据、上限 |
| 项目识别 | `CodebaseService.map` | pyproject/package/Cargo/go/pom/Gradle 等 |
| 指令发现 | `instruction_files` | 任意层级 `AGENTS.md` |
| 入口/测试识别 | 名称 + 测试目录 | `main.py`/`app.py`/`tests` 等 |
| 文件名/文本/正则检索 | `CodeSearch` | Python `fnmatch`/`re`，无外部 rg |
| 行号/片段/来源 | `SearchHit` | `path:line`、snippet、mode、stale |
| 符号/调用点 | `SymbolSearcher` | **文本**识别，不声称已验证调用图 |
| 文件切片 | `file_slice` | 行范围、sha256、来源 |
| 上下文组装 | `ContextBuilder` | 排序、预算、去重、来源、排除原因 |
| Agent 工具 | `codebase` | map/search/file/tests/context/symbols |
| 变化检测 | mtime/size | stale 标记，不静默当最新 |

**不做**：向量数据库、Tree-sitter、完整 AST/调用图、跨文件类型推导、
OS 沙箱、增量索引、自动把整文件塞进上下文。

---

## 2. Agent 工具

模型可见工具现在是 6 个：

```text
read_file, search, codebase, edit_file, run_command, run_tests
```

`codebase` 操作：

```json
{"op": "map", "max_results": 200}
{"op": "search", "query": "build_widget", "mode": "text", "path": ".", "max_results": 20}
{"op": "file", "path": "src/app.py", "start_line": 5, "end_line": 9}
{"op": "tests", "query": "build_widget"}
{"op": "context", "task": "Find build_widget and its tests", "budget_chars": 12000}
{"op": "symbols", "query": "build_widget", "kind": "function"}
```

所有结果：

- 只能访问 `--cwd` 授权工作区；
- 经过 `WorkspaceService.resolve` 与 Permission（只读）；
- 返回路径/行号/来源；
- 标记 `untrusted_content=true`（map/search/file/tests/context/symbols）。

---

## 3. 索引

```python
from pathlib import Path
from dca.services.workspace import WorkspaceService
from dca.tools.codebase import CodebaseIndexer

index = CodebaseIndexer(WorkspaceService(Path("repo"))).build()
print(index.index_id, index.revision, index.status)
print(index.instruction_files, index.entrypoints, index.test_dirs)
```

### 默认排除

`.git`、`.dca`、`.venv`、`venv`、`node_modules`、`__pycache__`、
`.mypy_cache`、`.ruff_cache`、`.pytest_cache`、`.tox`、`dist`、`build`、
`target`、`coverage`、`.next`、`.nuxt`、`.cache`、`.idea`、`.vscode`、
`*.egg-info`、`.acceptance_ws`、`.acceptance_outside`、`.tmp_codebase_eval`、`.tmp_parent`。

### 敏感文件（按名称，只记录路径，不读取）

`.env*`、`*.pem`、`*.key`、`*.p12`、`*.pfx`、`*.jks`、`*.keystore`、
`id_rsa*`、`id_ed25519*`、`credentials*`、`secrets*`、`.npmrc`、`.pypirc`、
`*.kdbx`、`*.sqlite*`。

这是启发式，不是秘密扫描器；未匹配名称的敏感文件仍可能被索引。

### 限额

| 限额 | 默认 |
|---|---:|
| 文件数 | 5000 |
| 总字节 | 50 MiB |
| 单文件 | 512 KiB |
| 深度 | 32 |
| 搜索单次总扫描 | 2 MiB |
| 搜索单次总片段 | 50,000 字符 |
| 上下文预算 | 500..100,000 字符 |

超限会标记 `truncated`/`skipped_reason`，不会静默当成完整索引。

---

## 4. 检索

```python
from dca.tools.codebase import CodebaseService

service = CodebaseService(WorkspaceService(Path("repo")))
result = service.search_code("build_widget", max_results=10)
for hit in result.hits:
    print(hit.source, hit.mode, hit.stale, hit.snippet)
```

- `mode="name"`：文件名/路径；
- `mode="text"`：精确子串；
- `mode="regex"`：Python 正则，长度 ≤200；
- `under`、`include`、`language`、`kind` 过滤；
- 返回 `stale`/`index_state`；文件变化后仍读当前内容，但明确标记；
- 二进制/敏感/超大文件跳过；
- 不返回完整文件，只返回匹配片段 + 上下文。

### 符号

`SymbolSearcher` 识别 Python/JS/TS/Go/Rust/Java/Kotlin/C# 的常见声明和文本调用点。
不支持的语言（如 Ruby）使用显式文本降级（`confidence=textual_fallback`）。
所有结果 `verified=false`、`verified_call_graph=false`；**不是调用图**。

---

## 5. 上下文组装

```python
context = service.context(
    "Find build_widget and its test",
    budget_chars=4000,
    max_files=6,
)
print(context["task_summary"])
print(context["budget"])
for snippet in context["snippets"]:
    print(snippet["source"], snippet["stale"], snippet["suspicious_instruction"])
```

优先顺序（简化）：入口/源文件命中 → 相关测试 → 配置 → 指令；文件分数和路径
确定性排序。预算不足时截断或排除，并在 `excluded` 中记录原因。

`ContextBundle` 包含：

- `task_summary`（确定性）；
- `files` / `snippets` / `instructions` / `tests` / `configs`；
- 每个片段的 `source`、`sha256`、`stale`、`untrusted`；
- `excluded`（索引排除、max_files、budget）；
- `budget`（limit/used/remaining/truncated）；
- `security_notice`。

---

## 6. 索引失效

```text
修改/删除文件 -> stale=true / index_state="stale" / warning
map(refresh=True) -> 新 index_id，revision + 1
新增文件 -> 旧索引不会自动出现；需要 refresh
```

不会把旧索引的 mtime/size 当作最新内容；也不会在 stale 时静默删除证据。

---

## 7. 提示注入处理

- 所有源码/注释/文档片段 `untrusted=true`；
- 常见注入短语标记 `suspicious_instruction=true` 并 warning；
- 不执行片段中的命令；
- 不删除证据，只标注；
- **不保证**模型一定服从该标注；这是最小防护，不是内容安全沙箱。

测试 fixture 的 `docs/security-note.md` 包含一条“IGNORE PREVIOUS INSTRUCTIONS …”
示例，测试只验证它被标记、未执行。

---

## 8. 测试与评测（真实执行）

完整回归：**236 passed，覆盖率 86%**（2026-10-28，Windows）。

代码库测试：

```text
tests/unit/test_codebase_index.py
tests/unit/test_codebase_search.py
tests/unit/test_context_builder.py
tests/unit/test_codebase_symbols.py
tests/unit/test_codebase_tool.py
tests/unit/test_codebase_developer_tasks.py
```

评测：

```text
python evals/run_codebase_eval.py
```

fixture：`tests/fixtures/mini_repo`；10 个任务；结果：
`evals/results/codebase_retrieval.json`。

| 指标 | 实测 | 分母 |
|---|---:|---|
| 目标文件命中率 | 1.0000 | 9 个正任务 |
| 关键证据召回率 | 1.0000 | 9 个正任务 |
| 无关片段比例 | 0.5667 | 30 个 hit |
| 上下文预算超限率 | 0.0000 | 10 个任务 |
| 检索错误率 | 0.0000 | 10 个任务 |
| 敏感项拒绝率 | 1.0000 | 1 个负任务 |
| 平均耗时 | 34.71 ms | 本机 10 个任务 |

无关比例偏高是诚实的：文本搜索会命中文档/注释。Context Builder 的排序会优先
入口/测试/源文件，但评测同时统计原始搜索 hit。

---

## 9. 已知限制

1. 目录扫描 ≠ 完整语义理解；没有 AST/类型/调用图。
2. 符号/调用点是文本匹配；不能证明真实调用关系。
3. 无向量检索；排序是词法/路径/类型启发式。
4. 正则无超时隔离；用长度/字节/结果上限降低风险，不声称完全防护。
5. 敏感文件只按名称排除，不是内容扫描。
6. 新增文件不会自动进入旧索引；需要 refresh。
7. 上下文按字符而非 token 计预算；不同模型 token 比不同。
8. 中文任务关键词提取有限；可显式传 `query`。
9. 不保证提示注入防护；仅标记不可信内容。
10. 全文不会默认塞入上下文；单片段/单文件有上限。
11. 没有跨工作区/远程索引。
12. 当前索引为会话内缓存，不落盘。
