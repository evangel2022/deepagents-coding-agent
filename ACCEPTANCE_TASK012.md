# 任务 012 验收报告 · 持久化模型设置

- 日期：2026-10-29
- 仓库：`E:\deepagents-coding-agent`
- 环境：Windows、Python 3.12.13、DeepAgents 0.7.32、LangGraph 1.2.18、
  Textual 8.2.8、Rich 15.0.0
- 结论：**配置、凭据、模型工厂、TUI 设置、连接测试与本地 OpenAI-compatible
  真实请求链路已实现并通过自动化测试；外部付费 provider 未验证**

---

## 1. 配置路径与结构

TUI 默认（用户要求工作区内可写）：

```text
<workspace>\.dca\model-config.json
```

库级 `default_config_path()` 仍为 `%APPDATA%\dca\config.json`；`DCA_CONFIG_HOME`
可显式覆盖两者。

示例结构：

```json
{
  "version": 1,
  "active_profile": "default",
  "profiles": {
    "default": {
      "provider": "openai-compatible",
      "model_name": "my-model",
      "base_url": "https://gateway.example/v1",
      "temperature": 0.2,
      "max_output_tokens": 4096,
      "timeout_s": 120,
      "credential_ref": "dca-model-..."
    }
  }
}
```

`credential_ref` 不是密钥。普通配置不含 `api_key`/`key`。

---

## 2. Windows 凭据

实现：`src/dca/model_config.py::WindowsCredentialStore`

- `advapi32.CredWriteW` 写入；
- `advapi32.CredReadW` 读取；
- `CredDeleteW` 删除；
- Generic credential，目标名 `DCA/model/dca-model-...`；
- 没有 keyring/pywin32 依赖；
- 后端不可用抛 `credential_backend_unavailable`，无明文 fallback；
- 实际 Windows 集成测试：

```text
tests/unit/test_model_config.py::test_windows_credential_manager_real_integration
PASSED
```

验证了真实写入、读取、删除；测试后删除测试凭据。

---

## 3. 实现文件

- `src/dca/model_config.py`
  - `ModelProfile` / `ModelConfig` / `ModelConfigStore`
  - `ModelConfigService`
  - `MemoryCredentialStore`（测试替身）
  - `WindowsCredentialStore`
  - `UnavailableCredentialStore`
  - `build_chat_model`
  - `select_startup_model`
- `src/dca/tui/settings.py`
  - `/settings` 设置 Modal
- `src/dca/tui/app.py`
  - `/settings`、`/model test`、保存后切换
- `src/dca/tui/controller.py`
  - 活动 profile、真实模型切换、busy 保护
- `src/dca/cli/main.py`
  - TUI 启动时 explicit > persisted > `DCA_MODEL` 解析
- `docs/MODEL_CONFIG.md`
- `tests/unit/test_model_config.py`
- `tests/unit/test_tui.py` settings 测试

---

## 4. 已实现功能

### 配置

- 多个命名 profile；
- 默认 active profile；
- provider、base URL、model ID、temperature、max output tokens、timeout；
- 原子 JSON 写入（temp + fsync + `os.replace`）；
- 配置损坏明确报错；
- 旧明文 `api_key`/`key` 拒绝读取，不删除用户文件；
- 显式 `--model` > 持久化 active > `DCA_MODEL`；
- 持久化 profile 缺少 key 时显式错误，不静默 fallback。

### TUI

- `/settings` 打开真实 Modal；
- API key 使用 password Input；
- 空白 key = 保留旧 key；
- 保存后创建真实模型实例；
- 取消不修改已保存配置；
- 清除 key 需两次确认；
- `/model test` 发起真实网络请求（本地 OpenAI-compatible 服务已实测）；
- busy 时禁止切换。

### 模型工厂

`openai` / `openai-compatible`：

```python
ChatOpenAI(
    model=...,
    api_key=...,
    base_url=...,
    temperature=...,
    max_completion_tokens=...,
    timeout=...,
    streaming=True,
)
```

实际测试了构造出的 `ChatOpenAI` 的 model/base_url/temperature/max tokens/timeout；
`tests/e2e/test_task012_settings_flow.py` 使用本机 HTTP OpenAI-compatible 服务，
实际发送 ChatOpenAI 请求；未联系外部付费 provider。

---

## 5. 实际测试结果

```text
.\.venv\Scripts\python.exe -m pytest -q
250 passed, 0 skipped, exit 0

coverage total: 86
ruff format/check: exit 0
mypy: 0 issues in 58 source files
```

模型配置测试：

```text
tests/unit/test_model_config.py
18 passed
```

包含：

- profile roundtrip / 多 profile；
- URL/model/参数校验；
- 明文 key 拒绝；
- key 不落普通配置；
- 凭据写入失败不改旧配置；
- 配置保存失败保留旧文件；
- 后端不可用不退化明文；
- ChatOpenAI 参数传递；
- 连接成功、认证失败、超时、错误脱敏；
- 启动优先级；
- 切换失败保留旧模型；
- busy 禁止切换；
- Windows Credential Manager 真实读写删。

TUI settings 测试：

- 保存后重启可加载；
- 取消不修改配置；
- 保存后切换真实模型对象；
- reset 二次确认；
- `/model test` 真实配置路径。

### 真实本机 HTTP OpenAI-compatible 闭环

`tests/e2e/test_task012_settings_flow.py`（Windows-only）实际执行：

1. 启动本机 `ThreadingHTTPServer`，实现 `/v1/chat/completions`（含 SSE）；
2. TUI `/settings` 填写 `openai-compatible`、本机 Base URL、模型、dummy API key；
3. Save + `/model test`，ChatOpenAI 实际向本机发请求；
4. 关闭 TUI；
5. 新建 `ModelConfigService` / `TuiController`（模拟重启），从同一配置路径和
   Windows Credential Manager 恢复；
6. 修改模型名 `local-model-2`，Save + `/model test`；
7. 在 TUI 输入 `say hello`，真实 Agent 发起 ChatOpenAI 请求；
8. 检查服务器收到 `/v1/chat/completions`、`local-model-2`、Authorization 存在，
   但不记录 key；
9. 检查配置、TUI transcript、临时目录所有文本文件中没有 dummy key。

实际结果：**1 passed**。这是本机 loopback 真实 HTTP，不是外部 provider。

---

## 6. 未验证 / 剩余限制

| 项 | 状态 |
|---|---|
| 真实外部 provider 网络请求 | **未验证**；无 key；已用本机 OpenAI-compatible 服务验证真实 HTTP 请求链路 |
| 真实 provider token/connection 延迟 | **未验证** |
| 非 Windows 凭据后端 | 不可用；明确拒绝明文 fallback |
| 模型列表发现 | 未实现；手输 model ID |
| Anthropic/Google 等 provider | 未实现；当前只支持 openai/openai-compatible adapter |
| 旧明文配置自动迁移 | 未实现；只拒绝并提示手动迁移 |
| 多 profile 的 TUI 列表切换 UI | 只支持输入 profile name / active profile |
| 真实 Windows Credential Manager 故障注入 | 只测了正常写读删与不可用替身 |
| 真实 Windows TUI 鼠标/视觉 | 未验证（headless） |

---

## 7. 验收判断

**离线实现与自动化验收：通过。**

- TUI 可以配置 Base URL、模型名称和参数；
- API key 保存在 Windows Credential Manager，重启通过 profile 恢复；
- 普通配置无明文密钥；
- 可以测试连接（fake 路径；真实网络未验证）；
- 保存成功后创建真实模型对象，失败保留旧模型；
- 不支持参数/错误配置显式失败；
- 自动化测试覆盖配置、安全、切换和 TUI 取消。

**不能声称：真实外部模型已连接成功。**
