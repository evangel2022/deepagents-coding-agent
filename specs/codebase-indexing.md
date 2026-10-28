# SPEC · 代码库索引（Codebase Index）

- 状态：**已实现 v0.1**
- 版本：1.0
- 适用：Tool Layer、Codebase Service、测试/评测
- 关联：`specs/code-search.md`、`specs/context-builder.md`、
  `docs/CODEBASE-UNDERSTANDING.md`

---

## 1. 目的与边界

代码库索引是一个**受控的目录清单 + 元数据**，用于定位文件、识别入口/测试/配置/
指令文件，并为搜索和上下文提供候选集。

它**不是**完整语义模型：

- 不推断动态调用、import 解析、类型流；
- 不保证文件内容在索引后未变化；
- 不把目录扫描结果冒充“理解”；
- 不读取敏感文件内容；
- 不跟随符号链接/junction。

## 2. API 与数据

`CodebaseIndexer(workspace, max_files=5000, max_total_bytes=50 MiB, max_file_bytes=512 KiB).build()`

返回 `CodebaseIndex`：

| 字段 | 说明 |
|---|---|
| `index_id` / `revision` | 本次索引标识；refresh 后 revision 增加 |
| `workspace_root` / `real_root` | 授权工作区 |
| `created_at` / `updated_at` | UTC ISO-8601 毫秒 |
| `status` | `complete` / `partial` / `truncated` |
| `files` | 已扫描文件；含 path、kind、language、size、mtime、flags、skip/error |
| `excluded_dirs` / `excluded_files` | 排除路径与原因 |
| `issues` | 无法读取/索引的路径及原因 |
| `project_types` | 由根目录标记识别的项目类型 |
| `instruction_files` | `AGENTS.md` 路径 |
| `entrypoints` | 常见入口文件 |
| `test_dirs` | `tests`/`test`/`__tests__`/`spec`（`specs/` 是规格文档，不算测试目录） |
| `total_files_seen` / `total_bytes_seen` | 扫描规模 |
| `limits` | 实际生效上限 |
| `warnings` | 截断/部分索引警告 |

`CodebaseService` 缓存索引：

- `get_index(refresh=False)`；
- `map(max_files=200, refresh=False)` 返回摘要 + `stale`/`stale_files`；
- `stale_files()` 比较索引时 mtime/size 与当前文件状态。

## 3. 扫描规则

### 3.1 授权范围

- 根只能是传入的 `WorkspaceService` 根；
- 不使用 `..`、绝对路径或用户临时目录；
- 所有文件/目录路径来自根下的 `os.scandir`。

### 3.2 默认排除

`.git`、`.dca`、`.hg`、`.svn`、`.venv`、`venv`、`env`、`node_modules`、
`__pycache__`、`.mypy_cache`、`.ruff_cache`、`.pytest_cache`、`.tox`、`dist`、
`build`、`target`、`coverage`、`.next`、`.nuxt`、`.cache`、`.idea`、`.vscode`，
以及 `*.egg-info`、`.acceptance_ws`、`.acceptance_outside`、`.tmp_codebase_eval`、
`.tmp_parent`。

### 3.3 敏感文件

按名称匹配并只记录路径/reason，不读取内容：

`.env`、`.env.*`、`*.pem`、`*.key`、`*.p12`、`*.pfx`、`*.jks`、`*.keystore`、
`id_rsa*`、`id_ed25519*`、`credentials*`、`secrets*`、`.npmrc`、`.pypirc`、
`*.kdbx`、`*.sqlite`、`*.sqlite3`。

> 这是名称启发式，不替代秘密扫描；未匹配的敏感文件仍可能被索引。

### 3.4 链接

`DirEntry.is_symlink()` 或 `FILE_ATTRIBUTE_REPARSE_POINT`（Windows junction）
一律记录 `symlink_not_followed`，不遍历。因此索引不会因链接逃逸到工作区外，
也不会形成环。

### 3.5 文件元数据

每个文件记录：

- 相对 POSIX 路径；
- 主类型 `source/test/config/doc/instruction/entrypoint/other`；
- 语言（后缀映射）；
- 字节数；
- mtime（ns + ISO）；
- `is_test` / `is_entrypoint` / `is_config` / `is_instruction` / `text`；
- 超限时 `skipped_reason=file_too_large`；
- 无法 stat 时 issue（不中断整次索引）。

### 3.6 规模上限

| 上限 | 默认 | 行为 |
|---|---:|---|
| 文件数 | 5000 | 达到后 `truncated` 并停止 |
| 总字节 | 50 MiB | 达到后 `truncated` 并停止 |
| 单文件 | 512 KiB | 记录元数据，`skipped_reason=file_too_large`，不进入搜索/上下文 |
| 目录深度 | 32 | 不深入更深层 |

### 3.7 识别规则

- 项目：`pyproject.toml`/`setup.py`/`requirements.txt` → python；`package.json` → node；
  `Cargo.toml` → rust；`go.mod` → go；`pom.xml`/`build.gradle` → java；
  `Gemfile` → ruby；`composer.json` → php；`*.csproj` → csharp。
- 指令：文件名 `AGENTS.md`（大小写不敏感）。
- 入口：`main.py`、`__main__.py`、`app.py`、`cli.py`、`server.py`、`manage.py`、
  `index.js/ts`、`main.js/ts/go/rs`、`Program.cs` 等。
- 测试目录：`tests`、`test`、`__tests__`、`spec`；`specs/` 是规格文档，不作为测试目录。
- 测试文件：`test_*.py`、`*_test.py`、`*.test.ts`、`*.spec.ts` 等。
- `tests/fixtures/`、`tests/helpers/` 等保留为测试数据/辅助代码，不标记为测试代码。

## 4. 索引失效

- 搜索/上下文/文件切片在读取前比较索引 mtime/size；
- 变化 ⇒ `stale=true`、`index_state="stale"`，并写入 `stale_files`/warning；
- 不自动把旧索引结果标成最新；
- `map(refresh=True)` 重建并增加 revision；
- **新增文件不会自动出现在旧索引中**；需要 refresh。删除/修改会被标 stale。

## 5. 安全与限制

- 不是 OS 沙箱；索引读取范围由应用层 `WorkspaceService` 边界约束；
- 敏感文件只按名称排除，不能保证识别所有秘密；
- 大文件不读取内容，搜索/上下文会跳过；
- 不读取二进制内容；`.bin` 等只记录元数据；
- 索引摘要/路径可能包含敏感项目名，按工作区数据保护；
- 不是完整语义理解，不能据此声称“已理解全部调用关系”。

## 6. 测试映射

| 场景 | 测试 |
|---|---|
| 扫描、项目元数据、排除 | `tests/unit/test_codebase_index.py` |
| 工作区/符号链接边界 | 同上 |
| 无法读取文件 | `test_unreadable_file_is_recorded_without_aborting` |
| 限额/截断 | `test_index_limits_are_recorded` |
| 索引失效/refresh | `test_map_is_bounded_and_reports_staleness` |

## 7. 未实现

- 磁盘持久化索引（当前为会话内缓存）；
- 增量索引（每次 refresh 全量扫描）；
- 新文件自动失效检测；
- 语言 AST/语义索引；
- 秘密内容扫描（只做文件名）；
- 跨工作区索引。
