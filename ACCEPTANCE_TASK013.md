# Task 013 验收报告 · DeepSeek Provider 与 TUI 模型选择

- 日期：2026-10-29
- 仓库：`E:\deepagents-coding-agent`
- Python：3.12.13
- 依赖：`deepagents 0.7.32`、`langgraph 1.2.18`、`langchain 1.4.7`、
  `langchain-openai 1.7.3`、`textual 8.2.8`
- 结论：**DeepSeek provider、TUI 键盘模型菜单、真实模型实例切换、凭据与连接测试已实现；
  本机 loopback HTTP 已验证；真实 DeepSeek 服务、真实 API Key、DeepSeek 工具调用未验证**

---

## 1. 第一阶段：真实代码调查

### 1.1 TUI 入口

- `src/dca/cli/main.py::_cmd_tui`
  - 解析参数、打开工作区、创建 `TuiController`、调用 `run_tui`。
- `src/dca/tui/app.py::DcaTuiApp` / `run_tui`
  - Textual App、输入框、ChatLog、状态栏、斜杠命令。
- `src/dca/tui/controller.py::TuiController`
  - 持有真实 `model`、`ModelConfigService`、工作区、Session。

### 1.2 模型菜单（Task 013 前/后）

Task 013 前：

- `/model <string>` 只调用 `TuiController.set_model()`，改变的是字符串；
- 这是 UI 状态切换，不是真实模型切换。

Task 013 后：

- `/model` 打开 `src/dca/tui/model_menu.py::ModelMenuScreen`
  - 显示 profile、`provider:model`、key 是否配置、当前/活动标记；
  - 方向键 + Enter 选择，Esc 取消；
  - 提供 “Open model settings…” 打开 `/settings`。
- `/model list` 文本列表；
- `/model <profile>` 和 `/model <provider:model>` 调用
  `TuiController.select_model()`，创建真实模型实例；
- 原 UI-only `set_model()` 已删除。

### 1.3 模型工厂

- `src/dca/model_config.py::build_chat_model(resolved)`
  - 使用 `langchain_openai.ChatOpenAI`；
  - 支持 `openai`、`openai-compatible`、`deepseek`；
  - 不支持的 provider 抛 `UnsupportedProviderError`，不回退 OpenAI。

### 1.4 Agent 如何接收模型

真实调用链：

```text
TuiController.run_task
  -> CodeChangeWorkflow
  -> SessionAgentRunner.run
  -> TaskSessionManager.run(SessionConfig(model=self.model, ...))
  -> AgentAdapter(config.model, tools, ...)
  -> create_deep_agent(model=self._model, ...)
```

关键位置：

- `src/dca/workflow/runner.py::SessionAgentRunner`
- `src/dca/workflow/service.py::CodeChangeWorkflow`
- `src/dca/session/manager.py::TaskSessionManager.run`（约 `manager.py:432`）
- `src/dca/agent/adapter.py::AgentAdapter._build`（约 `adapter.py:183`）

`AgentAdapter` 在每次 `TaskSessionManager.run` 时创建，没有跨任务缓存一个旧模型
实例；`TuiController.model` 在下一轮通过 `SessionConfig` 传入。
切换模型不会重建持久化 Session；正在执行的 Session 使用启动时的模型。
`TuiController.select_model()` / `apply_profile()` 在 busy 时拒绝切换。

### 1.5 SDK 与版本

- DeepAgents：`0.7.32`
- LangGraph：`1.2.18`
- LangChain：`1.4.7`
- `langchain-openai`：`1.7.3`
- Textual：`8.2.8`
- `ChatOpenAI` 实际参数签名已通过本地 introspection 确认：
  - `model`、`api_key`、`base_url`、`temperature`、`timeout`、`streaming`
  - `use_responses_api`
  - `reasoning_effort`
  - `extra_body`
  - `max_completion_tokens`

### 1.6 配置位置与优先级

TUI 默认：

```text
<workspace>\.dca\model-config.json
```

该路径由 `workspace_config_path()` 产生；`DCA_CONFIG_HOME` 可覆盖。
普通配置只保存 `provider`、`model_name`、`base_url`、`temperature`、
`max_output_tokens`、`timeout_s`、`credential_ref`。

优先级：

```text
显式 --model > 持久化 active_profile > DCA_MODEL > 未配置
```

### 1.7 API Key 来源

- 有 `credential_ref`：Windows Credential Manager（`DCA/model/...`）；
- 没有 `credential_ref`：`DEEPSEEK_API_KEY` / `OPENAI_API_KEY` 进程环境变量回退；
- 有 `credential_ref` 但凭据缺失时**不会**改用 env key，避免静默换凭据；
- env key 不写入普通配置。

### 1.8 原有 `/model`、`/settings`、连接测试

Task 012 已存在：

- `/settings` 持久化 profile / Windows 凭据；
- `/model test` 真实网络请求；
- `SettingsScreen` 的 Test 按钮；
- `ModelConfigService.test_profile()`。

Task 013 扩展了 `/model` 菜单和 DeepSeek provider，没有创建第二套配置系统。

### 1.9 UI/测试框架

- UI：Textual `8.2.8`，`App.run_test()` / `Pilot` headless；
- 测试：pytest + pytest-asyncio；
- 本地 HTTP：Python stdlib `ThreadingHTTPServer`。

### 1.10 工具、流式、取消、异常

- 工具：`src/dca/tools/`，通过 `AgentAdapter` 的显式白名单注入；
- 流式：`AgentAdapter._run` 使用 LangGraph `stream(..., stream_mode=["messages", "values"])`；
- 取消：`CancelToken` + `TaskSessionManager` 的取消路径；
- 异常：`AgentError`/`CancelledError` 等映射到 Session 状态；
- 这些机制未因 Task 013 改动；既有测试覆盖。

---

## 2. DeepSeek Provider 实现

官方文档核对（2026-10-29）：

- <https://api-docs.deepseek.com/>
  - OpenAI base URL：`https://api.deepseek.com`
  - 当前模型 ID：`deepseek-flash`、`deepseek-v4-pro`
- <https://api-docs.deepseek.com/guides/thinking_mode/>
  - `thinking` / `reasoning_effort`
  - thinking 模式下 tools 需要回传 `reasoning_content`
- <https://api-docs.deepseek.com/quick_start/error_codes>
  - 401、402、422、429、500/503

实现：

```python
ChatOpenAI(
    model="deepseek-flash",
    api_key=resolved.api_key,
    base_url="https://api.deepseek.com",
    temperature=profile.temperature,
    timeout=profile.timeout_s,
    streaming=True,
    use_responses_api=False,
    reasoning_effort="none",
)
```

- DeepSeek 通过 OpenAI-compatible Chat Completions `/chat/completions`；
- 默认 Base URL 由 `effective_base_url()` 填充，用户可改；
- `max_output_tokens` 通过 `extra_body={"max_tokens": ...}` 发送，
  符合 DeepSeek 文档的 `max_tokens` 字段；
- 上限 393216，profile 校验；
- 当前 **关闭 thinking**：`reasoning_effort="none"`；
- 不暴露 `thinking` / `reasoning_effort` 的 TUI 控件；
- 不声称 thinking + tools 已支持。本仓库尚未验证 LangChain 对
  `reasoning_content` 的回传协议；
- `deepseek-v4-pro` 可手输，未作为默认模型验证。

---

## 3. 持久化与密钥安全

- 普通配置不含 API key；
- Windows Credential Manager 实际读写删测试通过；
- 凭据写入成功后配置保存失败会清理本次新凭据；
- 配置原子写入（temp + fsync + replace）；
- 旧明文 `api_key`/`key` 检测并拒绝读取；
- 错误与 TUI 输出经过 `redact_text`；
- `SettingsScreen` API key 是 password Input；
- 同一 Windows 用户账户下的恶意程序仍可能访问凭据，不能宣称跨账户隔离。

---

## 4. TUI 实际操作

```text
/settings
  Provider: deepseek
  Base URL: https://api.deepseek.com（选择 DeepSeek 后空值自动填充）
  Model: deepseek-flash（空值自动填充）
  API Key: 输入；password 掩码
  Save

/model
  键盘菜单；● 当前/活动；Enter 切换；Esc 取消
/model list
/model test
/model default
/model deepseek:deepseek-flash
```

切换成功后：

- 创建新的 `ChatOpenAI` 实例；
- 更新 `TuiController.model`；
- 状态栏 `model` 显示 `deepseek:deepseek-flash`；
- 下一轮 `TaskSessionManager` 使用新实例；
- 失败保留旧实例和旧 active profile（`apply_profile` 失败路径）。

---

## 5. 自动测试结果

实际执行：

```text
.\.venv\Scripts\python.exe -m pytest -q
294 passed, 0 skipped, exit 0
```

```text
coverage total: 84
ruff format/check: exit 0
mypy: 0 issues in 67 source files
```

关键测试：

- `tests/unit/test_model_config.py`（23 个）
  - DeepSeek 默认 base URL/model；
  - `ChatOpenAI` 的 `openai_api_base`、`use_responses_api=False`、
    `reasoning_effort="none"`；
  - payload 的 `max_tokens`；
  - env key 不写入配置；
  - 有 credential_ref 时缺凭据不退化 env；
  - `provider:model` selector；
  - 既有 profile/凭据/启动优先级/失败保留旧模型测试。
- `tests/unit/test_tui.py`（21 个）
  - DeepSeek `/settings` 默认值；
  - `/model` 键盘菜单切换；
  - 无匹配 profile 保留旧模型；
  - 原有 settings/审批/工作流/取消测试。
- `tests/e2e/test_task013_deepseek_local.py`（1 个）
  - 本机 loopback `/chat/completions`；
  - 实际 ChatOpenAI 请求；
  - 请求 path、`model=deepseek-flash`、Authorization 存在、
    `reasoning_effort=none`、`max_tokens=99`；
  - dummy key 不出现在请求记录中。
- 既有 Agent 工具/流式/取消测试继续通过。

---

## 6. 未验证事项

| 项 | 状态 |
|---|---|
| 真实 DeepSeek 服务连接 | **未验证**；无 DEEPSEEK_API_KEY |
| 真实 DeepSeek API Key | **未验证** |
| DeepSeek thinking 模式 | **未启用/未验证** |
| DeepSeek thinking + tool calls | **未验证**；官方要求 `reasoning_content` 回传 |
| DeepSeek 非 thinking tool calls | 本机 loopback 未构造工具调用；既有工具测试使用 fake model |
| 真实 DeepSeek 429/402/401 错误响应 | 分类代码已实现，真实响应未验证 |
| `deepseek-v4-pro` | 未真实验证 |
| 真实 Windows Terminal 人工视觉 | 未验证；headless Textual |
| 真实 Windows Credential Manager 故障注入 | 只测实际读写删与不可用替身 |

区分状态：

- **配置有效**：JSON 可加载、字段校验通过；
- **凭据存在**：Credential Manager 可读或 env 可读；
- **连接测试成功**：本机 loopback 已通过，真实 DeepSeek 未验证；
- **Agent 对话成功**：Task 012 本机 loopback 已验证通用链路；
- **工具调用成功**：既有 fake model 测试覆盖；DeepSeek 真实工具调用未验证。

---

## 7. 手动真实 DeepSeek 验收步骤

没有 API Key 时不应自动执行以下步骤。

```powershell
$env:DEEPSEEK_API_KEY = "<your-key>"
.\.venv\Scripts\dca.exe tui --cwd E:\deepagents-coding-agent
```

1. `/settings`
2. Provider 选择 `deepseek`
3. 确认 Base URL `https://api.deepseek.com`
4. Model 输入 `deepseek-flash`
5. 粘贴 API key，Save
6. `/model test`
7. `/model`
8. 选择 DeepSeek profile
9. 输入一个不需要写文件的只读任务，例如“解释当前工作区结构”
10. 检查状态栏、日志、`.dca/model-config.json` 无 key
11. 再测试一个工具调用任务（例如读取一个文件），观察是否成功；
    若出现 400/`reasoning_content` 相关错误，记录为未支持，不要改文档声称成功

验收时要分别记录：配置有效、凭据存在、连接成功、对话成功、工具调用成功。

---

## 8. 已知风险与建议

1. **真实 DeepSeek 未验证**：当前结论只到本机 loopback HTTP。
2. **thinking 被关闭**：牺牲 DeepSeek 的 reasoning 能力，换取避免未验证的
   `reasoning_content` 协议问题。
3. **工具调用**：官方支持工具调用，但本仓库没有真实 DeepSeek 证据；
   不应宣称完整 Coding Agent 工作流已在 DeepSeek 上运行。
4. **模型 ID 变动**：`deepseek-flash` 当前由 V4.1-Flash 服务；官方可能调整，
   文档和测试应定期复核。
5. **凭据边界**：同一 Windows 用户账户下的程序仍可能访问 Credential Manager。
6. **配置位置**：TUI 配置在工作区 `.dca`，不应提交到业务 Git；API key 不在该文件。
7. **selector 匹配**：`provider:model` 必须是唯一持久化 profile，否则报错；
   不自动创建 ephemeral profile。

---

## 9. 真实修改文件

新增：

- `src/dca/tui/model_menu.py`
- `tests/e2e/test_task013_deepseek_local.py`
- `ACCEPTANCE_TASK013.md`

修改：

- `src/dca/model_config.py`
- `src/dca/tui/controller.py`
- `src/dca/tui/app.py`
- `src/dca/tui/settings.py`
- `tests/unit/test_model_config.py`
- `tests/unit/test_tui.py`
- `docs/MODEL_CONFIG.md`
- `docs/TUI.md`
- `README.md`
- `AGENTS.md`
- `ARCHITECTURE.md`
- `DEVELOPMENT.md`
- `TESTING.md`

未执行 Git commit/reset/stash/checkout。
