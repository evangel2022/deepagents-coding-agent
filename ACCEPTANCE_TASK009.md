# 任务 009 验收报告 · Windows 执行安全与权限隔离

- 日期：2026-10-28
- 仓库：`E:\deepagents-coding-agent`
- 起始 HEAD：`c68ce6a`
- 起始状态：Task 008 的修改仍未提交；未 reset/stash/checkout/commit
- 环境：Windows、Python 3.12.13、DeepAgents 0.7.32、LangGraph 1.2.18
- 结论：**应用层权限/路径/审批加固通过；OS 级隔离与网络隔离未实现，不能判定为完整安全验收**

---

## 1. 实际调用链（源码）

```text
CLI
 -> TaskSessionManager.run
 -> build_tools (src/dca/tools/registry.py:64)
 -> AgentAdapter
 -> create_deep_agent (src/dca/agent/adapter.py:176)
 -> LangGraph ToolNode (工具集合白名单校验)
      read_file/search/codebase -> WorkspaceService.resolve/read/search
      edit_file -> PermissionService -> WorkspaceService.write_text
      run_command/run_tests -> PermissionService.evaluate
                               -> ExecutionService.run
                               -> subprocess.Popen(argv, shell=False)
```

关键实现：

| 位置 | 事实 |
|---|---|
| `src/dca/agent/adapter.py:68-79` | 替换 `FilesystemMiddleware`，移除 DeepAgents 内置文件工具 |
| `src/dca/agent/adapter.py:176-188` | `create_deep_agent` 后验证 ToolNode |
| `src/dca/tools/registry.py:350-390` | `run_command`：argv 校验、cwd resolve、Permission、Execution |
| `src/dca/tools/registry.py:393-460` | `run_tests`：policy command_id + Permission |
| `src/dca/services/permission.py` | allow/deny/ask/error、args_hash、审批、拒绝指纹 |
| `src/dca/services/execution.py:109-267` | `Popen(shell=False)`、cwd 边界、超时/取消、输出上限 |
| `src/dca/services/workspace.py:141-204` | 路径规范化、真实路径、symlink/junction、保留名 |
| `src/dca/session/manager.py:409` | PermissionService 与 workspace_root 的装配 |

未使用 `LocalShellBackend`；未接入 MCP；没有自定义工具绕过 ToolNode 白名单。

---

## 2. 本次修改

| 文件 | 修改 |
|---|---|
| `src/dca/services/policy.py` | `allow_shell` / `allow_network`，默认 false；非法布尔值 fail closed |
| `src/dca/services/permission.py` | shell/网络风险门；拒绝指纹；审批 session/workspace 绑定；`security.operation_denied` 事件 |
| `src/dca/services/execution.py` | `requires_isolation` fail-closed；凭据类 `env_extra` 名称拒绝 |
| `src/dca/services/workspace.py` | 扩展凭据目录/文件/证书后缀保护 |
| `src/dca/session/manager.py` | 把真实 `workspace_root` 注入 PermissionService |
| `tests/unit/test_permission.py` | shell/network 风险门、非交互拒绝、拒绝指纹、env、受保护路径、审批绑定 |
| `tests/unit/test_execution.py` | `requires_isolation` 不启动进程 |
| `specs/security-execution.md` | 威胁模型、权限模型、路径/执行/审批边界、隔离评估 |
| `SECURITY.md` | 0.4 安全边界、S9–S14 未验证项 |
| `README.md` / `TESTING.md` / `AGENTS.md` / `ARCHITECTURE.md` / `specs/workspace-and-tools.md` | 同步实现与限制 |

---

## 3. 已验证的安全能力

| 能力 | 证据 |
|---|---|
| 工作区外/`..`/UNC/盘符/ADS/保留名/前缀混淆拒绝 | 既有 `test_workspace.py`、`test_workspace_edges.py` |
| symlink/junction 逃逸拒绝 | 既有 Windows 测试 |
| `.env`/`.ssh`/`.aws`/`.netrc`/`.npmrc`/证书等受保护 | 新 `test_protected_credential_paths` + 既有路径测试 |
| 文件工具审批失败不执行 | 既有 `test_deny_does_not_execute`、session 集成 |
| 命令 argv-only、`shell=False` | 既有 execution 测试 |
| shell/network allowlist 不再自动放行 | 新 `test_shell_and_network_allowlist_are_risk_gated`、非交互拒绝测试 |
| 拒绝后不能换工具路径执行同一 argv/cwd | 新 `test_denied_execution_cannot_be_retried_through_another_tool` |
| 审批参数改变拒绝 | 既有 `test_approval_args_mismatch` |
| 审批超时/取消/通道异常 fail-closed | 既有 permission 测试 |
| 审批请求绑定 session/workspace | 新 `test_approval_request_binds_session_and_workspace` |
| 敏感 env override 拒绝 | 新 `test_secret_environment_override_is_rejected` |
| 无隔离后端时 fail-closed | 新 `test_requires_isolation_fails_closed`（marker 未创建） |
| 超时/取消/输出截断/非零退出 | 既有 `test_execution.py` |
| 拒绝事件审计 | 新测试断言 `security.operation_denied` |
| Agent 不能拿到内置文件工具 | 既有 ToolNode 白名单测试（六个工具） |

### 实际命令与结果

```text
uv run python -m pytest -q
266 passed, 0 skipped, exit 0

uv run python -m coverage run --source=src/dca -m pytest -q
266 passed, exit 0
uv run python -m coverage report --format=total
87

uv run ruff format --check src tests
exit 0

uv run ruff check src tests
exit 0

uv run mypy src
Success: no issues found in 50 source files
```

---

## 4. 未验证 / 未实现

| 项 | 状态 |
|---|---|
| OS 文件系统隔离（AppContainer/Windows Sandbox/容器/VM） | **未实现** |
| 网络隔离/代理/防火墙阻断 | **未实现** |
| Docker daemon / WSL 隔离发行版是否可用 | **未验证**；只读探测到 CLI/WSL 可执行文件 |
| `requires_isolation` 的完整后端 | 只有 fail-closed 接口，没有可成功执行的隔离后端 |
| 任意脚本/`python -c` 的网络访问检测 | **未实现**；风险门是启发式 |
| 子进程工作区外访问/凭据读取 | **未阻止**；审批后的宿主机进程仍可访问 |
| 删除/移动/重命名工具的路径控制 | **未实现**（没有这些工具） |
| 句柄级路径安全/消除 TOCTOU | **未实现** |
| MCP 工具权限元数据 | **未接入 MCP** |
| 审计不可篡改/签名/哈希链 | **未实现**；JSONL 是可写文件 |
| exactly-once | **不承诺** |
| 真实模型安全红队 | **未验证**（无真实模型 key） |

只读隔离探测：

```text
docker=C:\Users\evangel\AppData\Local\Programs\DockerDesktop\resources\bin\docker.exe
wsl=C:\WINDOWS\system32\wsl.exe
WindowsSandbox=absent
```

只证明可执行文件存在，不证明 Docker daemon 或隔离功能可用。

---

## 5. 验收判断

| 验收项 | 结论 | 证据/限制 |
|---|---|---|
| 未授权工作区外文件访问被阻止 | **文件工具通过** | resolve + tests；已批准子进程仍可访问工作区外 |
| 危险 Shell 不绕过执行权限 | **应用层通过** | 默认无 allowlist → ASK；shell 解释器/网络客户端强制 ASK；解释器内脚本仍靠审批 |
| 后端不可用不退化 | **接口层通过，完整后端未实现** | `requires_isolation` fail-closed；没有隔离后端 |
| 审批绑定实际请求 | **通过** | args_hash 重算、session/workspace、mismatch、拒绝指纹 |
| 超时/取消经过测试 | **通过** | 既有 timeout/cancel 测试 |
| 关键安全事件可审计 | **部分通过** | 事件/JSONL；不是不可篡改审计 |
| Windows 兼容性实际验证 | **通过** | Windows 本机路径/进程测试 |
| OS 级隔离 | **未完成** | 明确标记，不宣称已实现 |
| 网络隔离 | **未完成** | 明确标记，不宣称已实现 |

**总判定：应用层安全加固通过；完整执行隔离验收未通过。**
