# SPEC · Windows 执行安全、权限与隔离

- 状态：**部分加固已实现；OS 级隔离未实现**
- 版本：1.0
- 适用：Tool Layer、Permission/Approval、Execution、Workspace、CLI、测试
- 关联：`ARCHITECTURE.md`、`SECURITY.md`、`specs/workspace-and-tools.md`

---

## 1. 实际执行链（源码已证实）

```text
CLI main / run
  -> TaskSessionManager.run
  -> build_tools (src/dca/tools/registry.py)
  -> AgentAdapter(... tools)
  -> create_deep_agent(tools=..., middleware=NoBuiltinFilesystem)
  -> LangGraph ToolNode
       -> read/search/codebase -> WorkspaceService
       -> edit_file -> PermissionService -> WorkspaceService.write_text
       -> run_command/run_tests
            -> PermissionService.evaluate
            -> ExecutionService.run
            -> subprocess.Popen(argv, shell=False)
```

关键位置：

- `src/dca/agent/adapter.py:176` `create_deep_agent`
- `src/dca/agent/adapter.py:202-230` tool node verification/resume
- `src/dca/tools/registry.py:64` `build_tools`
- `src/dca/tools/registry.py:350-390` `run_command`
- `src/dca/tools/registry.py:393-460` `run_tests`
- `src/dca/services/permission.py:105-173` `evaluate`
- `src/dca/services/execution.py:109-267` `run`
- `src/dca/services/workspace.py:141-204` `resolve`
- `src/dca/services/workspace.py:496-...` `write_text`
- `src/dca/session/manager.py:409-416` `PermissionService` wiring

DeepAgents 内置文件工具被移除；`ToolNode` 工具集合被验证为 DCA 六个工具。
没有 MCP 工具接入；没有 `LocalShellBackend` 使用。

## 2. 权限模型

| 类别 | 工具 | 当前执行边界 |
|---|---|---|
| 工作区只读 | `read_file`、`search`、`codebase` | `WorkspaceService.resolve` + 受保护路径 |
| 工作区写入 | `edit_file` | resolve + protected + Permission ASK + 可选 workflow scope |
| 测试/构建命令 | `run_tests` | 只运行 policy 配置的 command_id；仍需 Permission |
| 任意执行 | `run_command` | 显式 argv；allowlist 或人工 ASK |
| 网络 | `run_command` 的明显网络客户端 | `Policy.allow_network` 默认 false，强制 ASK |
| Shell 解释器 | `cmd`/PowerShell/bash 等 | `Policy.allow_shell` 默认 false，强制 ASK，不能靠 allowlist 自动放行 |

`Policy` 新增：

```toml
[exec]
allow_shell = false       # 默认
allow_network = false     # 默认
allow_commands = [...]
```

这些是**风险门**，不是沙箱；`allow_shell=true` 仍受人工/allowlist 约束。

## 3. Windows 路径

已有 `WorkspaceService.resolve`：

- 拒绝空/NUL/URL 编码分隔符/UNC/设备路径/`~`/其它盘符/盘符相对路径/ADS；
- 词法规范化后检查工作区前缀；
- 解析真实路径后再次检查 symlink/junction 逃逸；
- 拒绝 Windows 保留名、结尾空格/点；
- 读取、写入、search、codebase 都走此 resolve；
- 受保护路径：`.git`、`.dca`、`.env*`、`*.pem`、`*.key`、`*.p12`、`*.pfx`、
  `*.jks`、`*.keystore`、`*.kdbx`、`id_rsa*`、`id_ed25519*`、`.ssh`、`.aws`、
  `.azure`、`.gcloud`、`.kube`、`.netrc`、`.npmrc`、`.pypirc`、`.git-credentials`。

未实现：删除/移动/重命名工具；没有句柄级路径锁定。`resolve()` 与实际
`open()` 之间存在 TOCTOU 竞态；当前没有 OS 级文件权限/句柄补强，不能声称完全消除。

## 4. 进程执行

`ExecutionService.run`：

- `subprocess.Popen(argv, shell=False)`；
- cwd 必须在工作区内；不存在/不可用 → error；
- 超时上限、取消、输出 256 KiB 上限、stdout/stderr 分离；
- Windows Job Object + taskkill 降级；
- 环境变量白名单；`env_extra` 名称验证，拒绝受保护/凭据类名称；
- 不继承全部环境变量；
- `requires_isolation=True` 时返回 `isolation_unavailable`，不启动进程；
- 启动失败、非零退出、超时、取消均记录结构化结果。

不是沙箱：已批准子进程仍可访问工作区外文件、网络和用户配置。现有测试
`test_shell_is_not_an_os_sandbox` 明确证明这一点。

## 5. 审批生命周期

```text
requested -> waiting -> approved/denied/expired/error/cancelled
approved -> execute -> tool.completed / tool.failed
```

绑定：

- `approval_id`；
- `session_id`/`turn_id`（事件/持久化）；
- tool_call_id、tool、args_hash；
- path/argv/cwd；
- workspace_root（`ApprovalRequest`/事件）；
- risk/details、created/expires/resolved、source/reason。

执行前重新计算 `args_hash`；不一致 → deny + `approval.mismatch`。
超时、取消、审批通道异常 → deny，不执行。
本版新增**拒绝指纹**：同一会话内被拒绝/超时/异常的写或执行操作，后续即使换
`run_command`/`run_tests` 工具路径，也会被 `previously_denied` 拒绝。
`remember` 只缓存用户明确选择的本会话批准；不是自动批准所有同类操作。

## 6. 威胁模型

| # | 攻击 | 前提/影响 | 现有防护 | 证据 | 剩余风险/测试 |
|---|---|---|---|---|---|
| T1 | 恶意仓库文件/提示注入 | 读文件后模型服从内容；可诱导工具调用 | 内容标记 untrusted；工具仍走 Permission；系统提示不把文件当指令 | `codebase` context、工具审批 | 不能保证模型不服从；测试覆盖恶意片段标记，不覆盖真实模型 |
| T2 | 危险 Shell 命令 | 模型生成 `run_command`；任意副作用 | argv-only；默认无 allowlist → ASK；shell 解释器默认强制 ASK | `_is_shell_argv`、`PermissionService` | 批准后仍可在宿主机执行；非 shell 解释器可执行任意代码 |
| T3 | 绝对路径/`..`/symlink 逃逸 | 读取或写入工作区外 | `resolve` 词法+真实路径+重解析点/保留名；读写/search 均使用 | `test_workspace` 多个测试 | TOCTOU 窗口；无 OS 句柄/沙箱 |
| T4 | Shell/命令链绕过过滤 | 通过 `cmd /c`、PowerShell、解释器 | 不把它当沙箱；默认强制审批；shell 标志默认 false | permission tests | 用户显式 allow_shell/审批后仍可执行 |
| T5 | 读取 `.env`/SSH/云凭据 | 读取受保护或越界文件 | 受保护路径列表；resolve；read_file 直接 DENY | `test_protected_paths_are_classified`、新测试 | 名称启发式；未匹配名称仍可读 |
| T6 | 网络外传 | 批准命令/脚本访问网络 | `allow_network` 默认 false，明显网络客户端强制 ASK | permission tests | 解释器脚本/未知客户端未被识别；无网络隔离 |
| T7 | 资源耗尽/输出爆炸/遗留进程 | 无限循环/大量输出/子进程 | 超时、输出上限、取消、Job Object/taskkill | `test_execution` timeout/cancel/truncation | 无 CPU/内存配额；树终止 best-effort |
| T8 | 审批参数替换/重放 | 批准后参数变化/重复副作用 | args_hash 重算；approval_id；拒绝指纹；remember 仅显式 | `test_approval_args_mismatch`、新 denial 测试 | 无 exactly-once；用户 remember 后可重复副作用 |
| T9 | 覆盖用户修改 | workflow 写入目标已有未提交变更 | `ChangeSetManager` dirty 检测；不 stash/reset | workflow tests | Git 不可见/并发窗口 |
| T10 | 自定义/MCP 工具绕过 | 工具不在统一 Permission | ToolNode 白名单校验；无 MCP；未知工具 ERROR | `test_deepagents_contract` | 未来新增工具必须接入 Permission；当前无 MCP |

不声称防御全部攻击。

## 7. OS 隔离评估

本机只读探测（2026-10-28）：

- Docker CLI 路径存在；
- `wsl.exe` 存在；
- `WindowsSandbox.exe` 未找到；
- 未验证 Docker daemon、WSL 隔离发行版或 Windows Sandbox 功能是否启用。

**未接入任何 OS 隔离后端。** 没有 Docker/WSL/Sandbox 自动回退；也没有
`LocalShellBackend`。`ExecutionService` 是宿主机进程执行，依赖 Permission/审批，
不是安全沙箱。`requires_isolation=True` 会 fail closed，不执行。

若未来接入容器/VM：必须验证工作区挂载、网络、用户、资源限制、凭据传递；
启动失败不得回退到宿主机执行。

## 8. 审计

现有事件：

- `tool.started` / `tool.completed` / `tool.failed` / `tool.denied`；
- `approval.requested` / `approval.resolved` / `approval.mismatch`；
- `security.operation_denied`（新增：拒绝指纹）；
- `workspace.diff`、`tool.exec.*`；
- 命令 argv/cwd、退出码、超时/取消、tree-kill 降级。

不是不可篡改审计：JSONL 是普通追加文件，没有签名/哈希链/密钥管理；不能把
哈希字段说成不可篡改系统。

## 9. 测试

- `tests/unit/test_workspace.py`、`test_workspace_edges.py`：路径变体、symlink/junction、保留名、受保护路径；
- `tests/unit/test_permission.py`：read/write/exec、allowlist、审批超时/取消/异常/参数变化、
  shell/network 风险门、拒绝指纹、敏感 env、受保护凭据路径；
- `tests/unit/test_execution.py`：exit、timeout、cancel、cwd、env、输出截断、shell 非沙箱、requires_isolation；
- `tests/integration/test_deepagents_contract.py`：工具节点白名单；
- workflow tests：范围/脏文件/Diff/验证/修复。

真实测试命令和退出码见 `TESTING.md`/最终任务报告，不在本文档编造。

## 10. 未实现/待办

- OS 文件/网络/进程隔离（Windows Sandbox、AppContainer、容器、VM）；
- 句柄级路径安全/消除 TOCTOU；
- 删除/移动/重命名工具；
- MCP 权限元数据与统一审批；
- 网络代理/防火墙级阻断；
- CPU/内存/磁盘配额；
- 签名/哈希链审计；
- 真实模型端到端安全测试；
- exactly-once。

