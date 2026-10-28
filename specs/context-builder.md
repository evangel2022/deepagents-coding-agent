# SPEC · 上下文组装（Context Builder）

- 状态：**已实现 v0.1**
- 版本：1.0
- 适用：Codebase Service、`codebase(op=context)`、Agent 上下文准备
- 关联：`specs/codebase-indexing.md`、`specs/code-search.md`

---

## 1. 输入与输出

输入：

```python
ContextBuilder(index, workspace).build(
    task,
    query="",
    budget_chars=12000,
    max_files=8,
    context_lines=2,
)
```

- `task`：用户任务；
- `query`：可选显式检索短语；
- 工作区来自 `CodebaseIndex`/`WorkspaceService`；
- 关键词由任务中的标识符/英文词提取（中文短句可能提取不到关键词；显式 query 可补足）；
- 预算为**字符**预算，不是 token。

输出 `ContextBundle`：

| 字段 | 说明 |
|---|---|
| `task_summary` | 确定性摘要（关键词、索引 revision、文件/片段数、预算） |
| `files` | 选中文件及 score/kind/language/stale/reasons |
| `snippets` | 关键片段：path、start/end line、source、text、sha256、stale、untrusted |
| `instructions` | `AGENTS.md` 片段（仍为 untrusted） |
| `tests` | 选中的测试文件 |
| `configs` | 选中的配置文件 |
| `excluded` | 排除项 + 原因（索引排除、max_files、budget） |
| `warnings` | stale、预算、提示注入、索引问题 |
| `budget` | limit/used/remaining/truncated |
| `security_notice` | 代码/注释/文档不可信，不得当作高优先级指令 |
| `untrusted_content` | 固定 true |

## 2. 排序算法（可解释、无向量库）

1. 从 task 提取最多 12 个 ASCII 标识符/词，去停用词；
2. 对 query 和最多 8 个关键词执行 text search；
3. 每条 hit 的分数 = `hit.score + term_weight`；
4. 对最多 5 个关键词做文本符号查找，加入函数/类/类型声明，score 8；
5. 加入相关测试（文件名 stem 匹配）、入口文件、配置文件、`AGENTS.md`，
   并把同目录 `models/types/schemas` 作为相关类型候选；
6. 文件按 `(-score, path)` 排序；`src/dca` 有路径优先级，`evals`/文档降权，
   避免评估脚本和说明文档压过实现代码；
7. 片段按行号排序。

未使用 embedding/向量数据库；排序结果可复现（同一 index、同一 task、同一文件状态
下顺序稳定）。

## 3. 预算与裁剪

- 片段文本逐字符计入预算；
- 按文件分数从高到低、文件内行号递增处理；
- 剩余空间 ≥ 80 字符：截断片段并保留，标记 `budget/truncated`；
- 剩余不足 80：丢弃片段，写入 `excluded(path, "budget", detail)`；
- 超过 `max_files` 的文件写入 `excluded(path, "max_files")`；
- 不静默丢弃：所有预算/文件数排除都在 `excluded` 中；
- 预算内尽量保留：入口、相关测试、配置、指令。

## 4. 来源、去重与变化

- 每个片段必须有 `path`、`start_line`、`end_line`、`source`；
- 精确重复（path+行范围+文本）只保留一次；
- 重叠但内容不同的片段可能同时保留（例如搜索片段与测试文件全文片段），
  这是有意保留上下文，不是“完整文件塞入”；
- 单片段/文件读取有上限；
- 读取前用索引 mtime/size 检查 stale；stale 片段保留但打标 + warning；
- 索引后新增文件不会自动出现；需要 refresh。

## 5. 恶意指令

- 代码、注释、文档都标记 `untrusted=true`；
- 检测常见提示注入短语（“ignore previous instructions”“system prompt”
  “run this command”“curl”“exfiltration”等），设置 `suspicious_instruction=true`
  并写 warning；
- **仅标记，不删除证据**；
- 不执行片段中的任何命令/指令；
- 该机制不能保证模型一定不服从注入；它是数据标记与最小防护，不是内容安全沙箱。

## 6. 测试映射

| 场景 | 测试 |
|---|---|
| 来源/测试/指令/预算 | `test_context_has_sources_tests_instructions_and_budget` |
| 确定性/去重 | `test_context_is_deterministic_and_deduped` |
| 预算耗尽 | `test_budget_exhaustion_is_explicit` |
| stale | `test_context_marks_stale_sources` |
| 恶意指令 | `test_untrusted_instruction_is_flagged_not_executed` |
| 工具 | `tests/unit/test_codebase_tool.py` |

## 7. 评测（实际数据）

`evals/run_codebase_eval.py` 在 `tests/fixtures/mini_repo` 上执行 10 个任务。
2026-10-28 实测（输出见 `evals/results/codebase_retrieval.json`）：

| 指标 | 值 | 分母 |
|---|---:|---|
| 目标文件命中率 | 1.0000 | 9 个正任务 |
| 关键证据召回率 | 1.0000 | 9 个正任务 |
| 无关片段比例 | 0.5667 | 全部 30 个 hit |
| 上下文预算超限率 | 0.0000 | 10 个任务 |
| 检索错误率 | 0.0000 | 10 个任务 |
| 敏感项拒绝率 | 1.0000 | 1 个负任务 |
| 平均耗时 | 34.71 ms | 10 个任务（本机） |

无关比例偏高是 text search 会命中文档/注释；Context Builder 的排序会把入口/测试
优先，但评测同时统计原始搜索 hit，因此该值如实偏高。没有伪造“低无关率”。

## 8. 未实现

- token 级预算（当前字符）；
- 向量/语义检索；
- 跨文件调用图；
- 自动选择任务相关测试（当前用文件名 stem 启发式）；
- 完整项目指令合并（只取 `AGENTS.md` 前 80 行/最多 3 个）；
- 增量索引。
