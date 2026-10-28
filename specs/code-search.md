# SPEC · 代码检索（Code Search）

- 状态：**已实现 v0.1**
- 版本：1.0
- 适用：Codebase Service、`codebase` 工具、测试/评测
- 关联：`specs/codebase-indexing.md`、`specs/context-builder.md`

---

## 1. 统一接口

`CodeSearch(index, workspace).search(query, mode=..., ...) -> SearchResult`

支持：

| 参数 | 含义 |
|---|---|
| `mode` | `name` 文件名/路径；`text` 精确文本；`regex` Python 正则 |
| `under` | 限定目录或单文件，必须经 `WorkspaceService.resolve` |
| `include` | glob（路径或 basename） |
| `language` | 索引语言过滤 |
| `kind` | `source/test/config/doc/instruction/entrypoint/other` |
| `max_results` | 1..100，默认 50 |
| `context_lines` | 0..5 |
| `case_sensitive` | 默认 true；name/text/regex 都生效 |

不使用外部 `ripgrep`：项目当前无 rg 依赖，Windows 安装/调用条件不稳定；使用
Python 标准库 `fnmatch`/`re`，无额外供应链和进程启动成本。若将来引入 rg，必须先
提供可用性探测和受控回退；本版没有。

## 2. 结果契约

每个 `SearchHit`：

| 字段 | 说明 |
|---|---|
| `path` | 相对工作区 POSIX 路径 |
| `line` / `column` | 1-based；name 模式为 1/1 |
| `source` | `path:line`（name 模式为 path） |
| `snippet` | 匹配行 + 前后上下文，单条最多 500 字符 |
| `mode` | `name`/`text`/`regex` |
| `match` | 实际匹配文本 |
| `stale` / `index_state` | 索引后文件是否变化 |
| `indexed_at` | 索引更新时间 |
| `sha256` | 实际读取内容（最多 max_file_bytes）的 hash；name 模式为 null |
| `context_before` / `context_after` | 上下行 |

`SearchResult` 还有：

- `match_count`/`total_matches`；
- `truncated`；
- `bytes_scanned`/`files_scanned`；
- `stale_files`；
- `errors`（binary、读取失败等）；
- `limits`；
- `untrusted_content=true`。

## 3. 限制与安全

| 限制 | 值/行为 |
|---|---|
| query 长度 | ≤ 200 字符 |
| max_results | ≤ 100 |
| context_lines | ≤ 5 |
| 单文件读取 | ≤ 512 KiB；`WorkspaceService.read_text` 最多 2000 行 |
| 总扫描 | ≤ 2 MiB/次 |
| 总片段 | ≤ 50,000 字符/次 |
| 正则 | Python `re`；拒绝 NUL/空 query；无超时隔离 |
| 路径 | 必须 resolve 到工作区；越界抛 `PolicyDenied` |
| 符号链接 | 索引不收录；搜索不会遍历 |
| 敏感文件 | 索引排除，搜索不可见 |
| 二进制 | `binary_detected` 时跳过并记录 error |
| 不可信内容 | 代码/注释/文档视为数据；工具结果标记 untrusted |

**正则风险**：Python `re` 没有超时。当前通过 query 长度、单文件/总字节和
结果上限降低风险，但不构成对灾难性回溯的完全防护；这是明确限制，未声称安全。

## 4. 文件变化

- 读取前比较 `mtime_ns` + `size`；
- 变化：仍返回当前内容，但 `stale=true`，`index_state="stale"`；
- 不静默复用旧 snippet 冒充最新；
- 删除/不可读：记录 error，不使整个搜索失败；
- 新增文件不在旧索引中，需 `map(refresh=true)`。

## 5. 文件切片

`file_slice(workspace, path, start_line, end_line, max_chars)`：

- 1-based，最多 2000 行/次；
- 返回 `source=path:start-end`、sha256、截断标志；
- 由 `codebase` 工具在 Permission 通过后调用；
- 输出标记 `untrusted_content=true`。

## 6. 测试映射

| 场景 | 测试 |
|---|---|
| 文件名/文本/正则 | `test_name_text_and_regex_search_have_accurate_locations` |
| 过滤/上限 | `test_search_filters_and_limits` |
| 非法 regex/空 query/越界 | `test_search_rejects_invalid_inputs_and_escape` |
| 变更 stale | `test_search_marks_files_changed_after_index` |
| 敏感/二进制 | `test_search_skips_sensitive_and_binary_content` |
| 行号/切片 | `test_file_slice_has_source_and_bounds` |
| name 不读文件 | `test_name_mode_does_not_read_whole_file` |

## 7. 未实现

- ripgrep/外部索引；
- 多行正则与跨行匹配；
- 正则超时/RE2；
- 增量索引；
- 语义相似度/向量检索；
- 完整文件内容自动入上下文（明确禁止）。
