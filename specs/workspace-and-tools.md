# SPEC · 工作区与工具契约（workspace-and-tools）

- 状态：**设计规格；v0.2.0 已实现 6 工具（含 codebase）**
- 版本：v1.2
- 适用：Tool Layer、Workspace Service、Execution Service、Permission Service 的实现者
- 关联：`ARCHITECTURE.md` §3.4/§3.6/§5、`SECURITY.md` §5/§7、`README.md`

---

## 0. 实现状态（2026-10-28）

| 工具 | 状态 | 实现说明 |
|---|---|---|
| `read_file` | ✅ | 行号、offset/limit、截断、二进制检测、编码降级；越界/受保护直接拒绝 |
| `search` | ✅ | list / glob / grep；默认跳过 `.git/.dca/node_modules` 等，不跟随符号链接 |
| `codebase` | ✅ | map/search/file/tests/context/symbols；来源/行号/stale/预算；只读 |
| `edit_file` | ✅ | create/overwrite/replace、`expected_sha256`、`replace_all`、原子写、Diff |
| `run_command` | ✅ | argv-only、cwd 边界、超时/取消、输出上限、Job Object/taskkill、环境白名单；`uses_shell=True` 拒绝 |
| `run_tests` | ✅ | 仅运行策略配置的 `command_id`；pytest 文本解析，无法解析则 `parser=raw`，不编造计数 |

未实现：`apply_patch`、删除工具、非 pytest 解析器、按行号区间替换、`search` 跟随符号链接。

### 0.1 写入范围守卫

`edit_file` 在 Permission 之前读取可选的 `ToolContext.write_scope`。只有工作流
提供的 `ChangeSetManager` 非空时才启用；越界/受保护/已有未提交修改的目标返回
结构化拒绝，不写文件。旧调用不设置该字段时行为不变。

与设计差异：

- `read_file` 工作区外：设计为 `ASK`，实现为 **`DENY`**（更严格）；
- `write_file` 名称统一为 `edit_file`（规格中的写工具）；
- 审计不保存完整 Diff，只保存 `diff_chars`；
- 审批时显示路径/模式/长度，完整 Diff 在执行后显示。

---

## 0. 目的与适用范围

**目的**：定义 6 个工具的输入输出、权限类别与失败语义，使 Tool Layer 的实现与评审有唯一依据。

**适用范围**：Tool Layer、Workspace Service、Execution Service、Permission Service 的实现与测试。
**不适用**：CLI 渲染细节（见 `specs/agent-execution-loop.md`）、部署运维。

---
## 1. 工作区模型

### 1.1 根

| 项 | 规则 |
|---|---|
| 来源 | `--cwd`（优先）→ 进程 cwd |
| 校验 | 必须存在、必须是目录、必须可读 |
| 规范化 | 词法规范化 + 真实路径解析；大小写按 Windows 规则 |
| 不变性 | 会话期间**不得变更**（变更即新会话） |
| 记录 | `session.started` 事件记录 `workspace_root` 与 `real_root` |

### 1.2 目录布局（〔计划〕）

```
<workspace>/
├── .dca/                      # 本产品状态（默认受保护，模型不可写）
│   ├── policy.toml            # 可选：项目策略
│   ├── sessions/<id>/
│   │   ├── events.jsonl       # 审计事件
│   │   ├── checkpoint.sqlite  # 或框架默认位置（见 DEVELOPMENT.md）
│   │   └── meta.json          # 会话元数据
│   └── tmp/                   # 原子写临时文件
└── ... 用户代码 ...
```

> **为什么放在工作区内**：研究 E11 表明 Windows 默认无 OS 隔离；
> 把状态放进工作区可以让用户看到、备份、删除，也避免污染 `%LOCALAPPDATA%`。
> 代价：需在 `.gitignore` 中忽略（实现时自动追加提示，不自动改文件）。

### 1.3 策略文件（〔计划〕，可选）

`.dca/policy.toml`（仅当用户创建时生效）：

```toml
# 已实现字段：allow_commands / allow_shell / allow_network / test.commands
[read]
allow_outside = false          # 设计建议；当前 read_file 越界直接 DENY

[write]
protect = [".git/**", ".dca/**", "**/*.pem", "**/id_rsa*"]

[exec]
allow_commands = ["git status", "git diff", "pytest", "python -m pytest"]
allow_shell = false            # 默认；true 才允许 shell 解释器自动 allowlist
allow_network = false          # 默认；true 才允许明显网络客户端自动 allowlist
timeout_s = 120                # 设计建议；当前 CLI/config 控制
test_timeout_s = 600

[secrets]
env_allowlist = ["PATH", "SystemRoot", "TEMP", "TMP", "USERPROFILE"]
```

**默认（无策略文件）**：使用 `SECURITY.md` §5.3 的默认表。**不是**“无策略 = 全放开”。

---

## 2. 跨工具不变量（所有工具必须满足）

| # | 不变量 | 违反后果 |
|---|---|---|
| I1 | 所有路径先经 `WorkspaceService.resolve()`，**禁止**工具内部拼接 | 视为安全缺陷 |
| I2 | 所有写操作**原子**（临时文件 + rename，失败回滚） | 数据损坏 |
| I3 | 所有输出有上限（见各工具），超限截断并 `truncated=true` | OOM / 上下文爆炸 |
| I4 | 所有错误结构化：`{status, error_type, message, retriable}` | 模型无法诊断 |
| I5 | 所有工具调用产生 `tool.started` 与唯一终态事件 | 审计不完整 |
| I6 | 参数中不得含明文密钥；写事件前打码 | 泄漏 |
| I7 | 工具**不自动重试**（由上层策略决定） | 非幂等重放 |
| I8 | 工具不修改会话状态（只返回结果） | 状态混乱 |

---

## 3. 工具 1：`read_file`

| 项 | 内容 |
|---|---|
| **用途** | 读取文本文件内容（带行号），供模型理解代码 |
| **权限类别** | `read` |
| **默认策略** | 工作区内 → `ALLOW`；工作区外 → `ASK`；受保护 → `DENY` |

### 输入

```json
{
  "path": "src/main.py",          // 必填，相对工作区或绝对（均走 resolve）
  "offset": 1,                     // 可选，1-based 起始行
  "limit": 400,                    // 可选，最多行数，默认 200，上限 2000
  "max_bytes": 262144              // 可选，默认 256 KiB，上限 1 MiB
}
```

### 输出

```json
{
  "status": "ok",
  "path": "src/main.py",
  "resolved_path": "C:\\ws\\src\\main.py",
  "content": "  1| ...\n  2| ...",
  "lines_returned": 400,
  "total_lines": 1200,
  "truncated": true,
  "encoding": "utf-8",
  "encoding_lossy": false,
  "sha256": "…",
  "binary_detected": false
}
```

### 失败

| 情形 | `error_type` | retriable | 模型可见 |
|---|---|---|---|
| 文件不存在 | `not_found` | 否 | 是 |
| 是目录 | `is_directory` | 否 | 是 |
| 超出大小 | `too_large`（返回 `truncated=true` 的部分内容） | — | 是 |
| 二进制 | `binary`（不返回内容，只返回 `binary_detected`） | 否 | 是 |
| 路径越界 | `policy_denied` | 否 | 是 |
| 编码错误 | `decode_error`（返回 lossy 结果 + 标记） | 否 | 是 |

### 审计字段

`path`（原始）、`resolved_path`、`bytes`、`sha256`、`truncated`、`decision`。

---

## 4. 工具 2：`search`

| 项 | 内容 |
|---|---|
| **用途** | 列目录 / 按 glob 找文件 / 按正则搜内容（三合一，减少工具数量） |
| **权限类别** | `read` |
| **默认策略** | 工作区内 → `ALLOW`；越界 → `ASK`/`DENY` |

### 输入

```json
{
  "mode": "grep",                  // "list" | "glob" | "grep"
  "path": "src",                   // 基准目录（默认工作区根）
  "pattern": "def main",           // mode=grep 时为正则；mode=glob 时为 glob
  "include": "*.py",               // 可选，文件名过滤（glob）
  "max_results": 50,               // 默认 50，上限 200
  "context_lines": 2               // 仅 grep，0-5
}
```

### 输出

```json
{
  "status": "ok",
  "mode": "grep",
  "matches": [
    {"path": "src/main.py", "line": 42, "text": "def main():"}
  ],
  "match_count": 1,
  "truncated": false,
  "scanned_files": 37
}
```

### 失败 / 限制

| 情形 | 行为 |
|---|---|
| 正则非法 | `error_type=invalid_pattern`（不崩溃） |
| 目录不存在 | `not_found` |
| 命中过多 | 截断到 `max_results`，`truncated=true` |
| 目录过大 | 扫描文件数上限 5000，超限停止并 `truncated=true` + `scan_limit_hit=true` |
| 跳过 | `.git`、`node_modules`、`.venv`、`__pycache__`、`.dca`（可在策略中改） |

> **不跟随符号链接**（默认）；如开启需记 `followed_symlinks=true` 并逐个审计。

---

## 5. 工具 3：`edit_file`（唯一的写工具）

| 项 | 内容 |
|---|---|
| **用途** | 创建/覆盖/精确替换文件内容；**原子** |
| **权限类别** | `write` |
| **默认策略** | 工作区内 → `ASK`（首次）/`ALLOW`（同文件本会话已批准）；越界 → `DENY`；受保护 → `DENY` |

### 输入

```json
{
  "path": "src/main.py",
  "mode": "replace",               // "create" | "overwrite" | "replace"
  "old_string": "def main():",     // mode=replace 必填
  "new_string": "def main() -> None:",  // 必填
  "replace_all": false,            // 可选
  "expected_sha256": "…",          // 强烈建议：乐观并发控制
  "create_dirs": false             // 是否自动创建父目录（默认否）
}
```

### 语义

| mode | 行为 |
|---|---|
| `create` | 文件必须**不存在**，否则 `already_exists` |
| `overwrite` | 文件必须**存在**（防止误建），整文件替换 |
| `replace` | `old_string` 必须**恰好出现一次**（否则 `ambiguous_match` / `not_found`） |

### 并发控制（重要）

- 若提供 `expected_sha256`：写入前重新计算文件 hash，不一致 ⇒ `stale_file`（**不写**）。
- 若未提供：仍记录 `sha256_before`，并在事件里标注 `no_precondition=true`。
- 〔决策〕**要求模型默认提供** `expected_sha256`（提示词中明确），以降低“基于过期内容覆盖”的风险。

### 原子写流程（对应 `ARCHITECTURE.md` §5.1）

```
1) resolve + 权限
2) 计算新内容（内存）
3) 写 <target>.dca-tmp-<rand>（同目录）→ flush → fsync
4) 若目标存在：rename 目标 → <target>.dca-bak-<rand>
5) rename 临时 → 目标
6) 删除备份
失败：回滚（rename 备份回目标；删除临时）
```

### 输出

```json
{
  "status": "ok",
  "path": "src/main.py",
  "bytes_written": 1234,
  "sha256_before": "…",
  "sha256_after": "…",
  "created": false,
  "backup_removed": true
}
```

### 失败

| 情形 | `error_type` | 是否写入 |
|---|---|---|
| 越界 / 受保护 | `policy_denied` | 否 |
| 陈旧（hash 不符） | `stale_file` | 否 |
| 多义匹配 | `ambiguous_match` | 否 |
| 磁盘满 | `io_error` | **回滚** |
| 权限（OS）拒绝 | `io_error`（含 Win32 码） | 否 |

---

## 6. 工具 4：`run_command`

| 项 | 内容 |
|---|---|
| **用途** | 执行一条命令（argv，不经 shell） |
| **权限类别** | `exec` |
| **默认策略** | 未列入 `allow_commands` ⇒ `ASK`（展示全文）；危险命令 ⇒ `DENY`/`ASK` |

### 输入

```json
{
  "argv": ["git", "status", "--short"],
  "cwd": ".",                      // 必须 resolve；默认工作区根
  "timeout_s": 120,                // 上限 1800
  "env_extra": {"FOO": "bar"},     // 受 allowlist 约束：只能设置，不能覆盖受保护变量
  "uses_shell": false,             // true 时必须审批 + 记录脚本全文
  "stdin": null                    // v1 不支持交互输入
}
```

### 输出

```json
{
  "status": "ok",
  "exit_code": 0,
  "stdout": "…",
  "stderr": "",
  "duration_ms": 123,
  "truncated": false,
  "timed_out": false,
  "cancelled": false,
  "tree_kill_degraded": false
}
```

**注意**：非零退出码**不是** `status=failed`，而是正常结果（`exit_code != 0`）。
只有 spawn 失败/超时/取消才是错误态。这与 Codex 一致（研究：非零退出作为正常输出回传）。

### 失败

| 情形 | `status` | `error_type` | 说明 |
|---|---|---|---|
| 超时 | `error` | `timeout` | 已终止进程树；`exit_code=124` 语义 |
| 取消 | `cancelled` | `—` | `cancelled=true` |
| spawn 失败 | `error` | `spawn_error` | 含 Win32 错误码 |
| cwd 越界 | `error` | `policy_denied` | 不执行 |
| 命令被拒 | `denied` | `policy_denied` | 不执行 |

### 安全约束

| 规则 | 说明 |
|---|---|
| 禁止 `shell=True` + 模型文本 | 若 `uses_shell=true`，必须 `ASK` 并记录完整脚本 |
| cwd 必须 resolve | 越界即拒绝 |
| env 白名单 | 见 `SECURITY.md` §7.2；`env_extra` 不能覆盖 `PATH` 等关键变量（除非策略显式允许） |
| 输出上限 | stdout/stderr 各 256 KiB |
| 进程树 | Job Object（Windows）/ 进程组（Unix） |

---

## 7. 工具 5：`run_tests`

| 项 | 内容 |
|---|---|
| **用途** | 运行项目测试（从配置解析命令），并**解析结果**为结构化摘要 |
| **权限类别** | `exec`（同 `run_command`，但更宽松的超时与更明确的展示） |
| **默认策略** | `ASK`（首次）→ 本会话同命令 `ALLOW` |

### 输入

```json
{
  "command_id": "unit",            // 来自 .dca/policy.toml 的 [test.commands.<id>]
  "extra_args": ["-k", "auth"],    // 可选，追加参数（需在白名单字符内）
  "timeout_s": 600
}
```

**若策略未定义 `command_id`**：返回 `error_type=no_test_command`，并提示用户配置。
**不允许**模型自由拼测试命令（那是 `run_command` 的职责，风险更高）。

### 输出

在 `run_command` 输出基础上增加：

```json
{
  "status": "ok",
  "exit_code": 1,
  "summary": {
    "passed": 12, "failed": 2, "skipped": 1, "errors": 0,
    "failed_tests": ["tests/test_auth.py::test_expired_token", "..."],
    "duration_ms": 5321
  },
  "parser": "pytest-json",          // 解析器标识；失败则为 "raw"
  "raw_truncated": false
}
```

### 解析策略

〔计划〕v1 只支持两种：

| 解析器 | 输入 | 说明 |
|---|---|---|
| `pytest-json` | pytest 的 `--json-report` 或 `-q` 文本 | 优先 JSON |
| `raw` | 无法解析时 | 返回原文摘要 + `parser="raw"`，**不猜测**结果 |

> **禁止**在解析失败时编造“12 passed”。编造测试结果是最严重的错误（见 `AGENTS.md` §3.2）。

---

## 8. 工具注册表与模型可见性

〔计划〕

```python
TOOLS = [read_file, search, codebase, edit_file, run_command, run_tests]

def model_visible_specs(ctx) -> list[ToolSpec]:
    """按安全等级与会话阶段决定模型能看到哪些工具。"""
```

| 场景 | 可见工具 |
|---|---|
| 默认（L1） | 全部 6 个 |
| L0 | 全部 6 个（但审批更宽松 —— 见 SECURITY） |
| 只读模式（`--read-only`，〔计划〕） | `read_file`, `search` |
| 审批被拒后 | 仍可见（模型可换方案），但同类调用会再次 ASK |

> 研究对照：Codex 用 `model_visible_specs()` 投影工具清单（`docs/06` §7），
> 我们保留这一机制，但 v1 不做按模型能力过滤。

---

## 9. 工具层与框架的边界

| 事项 | 归属 |
|---|---|
| 工具 schema 声明 | Tool Layer |
| 参数校验 | Tool Layer（在权限判定**之前**） |
| 权限判定 | Permission Service |
| 路径解析 | Workspace Service |
| 进程执行 | Execution Service |
| 结果转成模型消息 | Agent Adapter（追加到 messages） |
| 事件发布 | Tool Layer（调用 EventSystem） |

**禁止**：Tool Layer 直接构造 LangChain 的 message 对象——那会让工具层依赖框架，
违反 `ARCHITECTURE.md` R1 的精神（依赖方向）。工具只返回**普通 dict**。

---

## 10. 验收条件（工具层）

| # | 验收项 | 方法 | 通过标准 |
|---|---|---|---|
| T-1 | `read_file` 行号正确 | 读一个已知文件 | 行号与内容一致 |
| T-2 | `read_file` 截断 | 读大文件 | `truncated=true`，`lines_returned<=limit` |
| T-3 | `search` 三种模式 | 各跑一次 | 结果正确，`max_results` 生效 |
| T-4 | `edit_file` 原子性 | 制造写失败（只读目录） | 原文件不变 |
| T-5 | `edit_file` 乐观锁 | 先改文件再提交旧 hash | `stale_file`，不写 |
| T-6 | `edit_file` 多义匹配 | 构造两处相同 `old_string` | `ambiguous_match`，不写 |
| T-7 | `run_command` 非零退出 | 跑 `cmd /c exit 1` | `status=ok`, `exit_code=1` |
| T-8 | `run_command` 超时 | 跑 `ping -n 60 127.0.0.1` 且 timeout=1 | `timed_out=true`，进程消失 |
| T-9 | `run_command` cwd 越界 | cwd=`..` | `policy_denied`，未执行 |
| T-10 | `run_tests` 解析 | 跑一个含失败用例的项目 | `summary.failed>0` 且列出失败用例名 |
| T-11 | 输出上限 | 产生 >256KiB 输出 | `truncated=true` |
| T-12 | 审计完整 | 任意一次调用 | 有 `tool.started` + 终态事件 + 参数摘要 |

---

## 11. 未决问题

| 编号 | 问题 |
|---|---|
| W1 | 是否需要 `apply_patch`（多文件原子补丁）作为第 6 个工具 |
| W2 | `edit_file` 是否支持“按行号区间替换”（对模型更友好但更易错） |
| W3 | `run_tests` 的解析器是否需要支持 `unittest` / `jest` |
| W4 | `.dca/policy.toml` 的 schema 版本化策略 |
| W5 | 大文件读取的“分块续读”协议（当前只能靠 `offset`） |
