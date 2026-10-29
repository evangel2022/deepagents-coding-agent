# 模型配置与 Windows 凭据

## 配置位置

TUI 默认使用工作区内的：

```text
<workspace>\.dca\model-config.json
```

这是为了在 Windows/DSH `workspace-write` 受限沙箱下保证可写；`.dca` 是本产品状态
目录，不写入源码文件。普通配置仍只包含非秘密字段。

库级 `default_config_path()` 仍返回 `%APPDATA%\dca\config.json`；可用
`DCA_CONFIG_HOME` 同时覆盖两者。

测试通过注入临时 `ModelConfigStore` 隔离。

## 受限沙箱 / 配置目录不可写

在极端情况下工作区 `.dca` 也不可写，TUI 会显示 `config_write_failed`，不会让
Textual traceback 把 API Key 打进界面。

如果该目录不可写：

- 优先退出受限沙箱/切换到完整权限后重启 TUI；
- 或显式指定一个可写目录：

```powershell
$env:DCA_CONFIG_HOME = "D:\dca-config"
dca tui
```

`DCA_CONFIG_HOME` 只改变普通配置文件位置；API Key 仍走 Windows Credential Manager。
不要把 `DCA_CONFIG_HOME` 指向包含真实机密的共享目录。

**安全提醒**：如果 API Key 曾出现在 Textual traceback、终端回滚区、截图或日志中，
应立即在 provider 控制台撤销并轮换该 key。当前实现已捕获保存异常并阻止新的
traceback 把 key 暴露到屏幕，但无法清除已经写入终端历史/截图的旧值。

普通配置只保存：

```json
{
  "version": 1,
  "active_profile": "default",
  "profiles": {
    "default": {
      "provider": "deepseek",
      "model_name": "deepseek-flash",
      "base_url": "https://api.deepseek.com",
      "temperature": 0.2,
      "max_output_tokens": 4096,
      "timeout_s": 120,
      "credential_ref": "dca-model-..."
    }
  }
}
```

`credential_ref` 是 Windows Credential Manager 的引用，不是密钥。

## 密钥存储

Windows 实现使用 `advapi32.CredWriteW/CredReadW/CredDeleteW`，凭据类型为
Generic，目标名前缀 `DCA/model/`。使用当前 Windows 用户的凭据库。

- 没有 keyring/pywin32 依赖；
- 不支持凭据后端时返回明确错误，**不会**回退为明文；
- 同一 Windows 用户账户下的恶意程序仍可能访问同一凭据；凭据存储不是跨账户隔离；
- 写入新 key 成功后才更新配置引用；配置写入失败时旧配置/旧 key 保持不变；
- 清除 key 需要 TUI 中连续点击两次确认。

## TUI 操作

```text
/settings         打开模型设置面板
/model            打开键盘模型选择菜单；Esc 取消
/model list       列出 profile、provider:model、key 状态
/model test       对当前持久化 profile 发起真实网络请求
/model <profile>  切换到持久化 profile，并创建真实模型实例
/model deepseek:deepseek-flash
                  按 provider:model 选择唯一匹配的持久化 profile
```

设置面板字段：

- Profile name
- Provider：`openai` / `openai-compatible` / `deepseek`
- API Base URL
- Model ID
- API Key（password 输入；空白表示保留已有 key）
- Temperature
- Max output tokens
- Request timeout

选择 `deepseek` 时，表单会把空的 Base URL 填为 `https://api.deepseek.com`，
把空的 Model ID 填为 `deepseek-flash`；仍可手工覆盖。

Save 会先写凭据并原子替换普通配置，再创建新的 `ChatOpenAI` 实例并切换活动模型。
创建失败时保留旧模型实例。

## Base URL

- 只接受 `http`/`https`；
- 不接受 URL 内嵌用户名/密码、query、fragment；
- 不自动追加 `/v1` 或 `/chat/completions`；用户提供的路径原样传给 ChatOpenAI；
- 末尾斜杠不重复拼接；实际 API 路径行为由所安装的 ChatOpenAI/provider 决定；
- `openai-compatible` 必须显式提供 base URL。

## 优先级

TUI 启动时：

1. 显式 `--model` 参数；
2. 持久化的 `active_profile`；
3. `DCA_MODEL` 环境变量；
4. 无模型，进入 TUI 后用 `/settings` 配置。

如果持久化 profile 存在但没有可用 key，会报错并提示 `/settings`，不会静默改用其他
环境凭据。没有 `credential_ref` 时，`DEEPSEEK_API_KEY` / `OPENAI_API_KEY` 可作为
**进程环境变量**回退来源；环境变量不会被写入普通配置。

`/model` 选择持久化 profile 后创建真实模型实例，下一轮任务使用新实例；不是只改
UI 字符串。正在运行的任务不会被静默切换；busy 时设置/切换会被拒绝。

## DeepSeek Provider

依据官方文档（2026-10-29 抓取）：

- Base URL：`https://api.deepseek.com`
- Chat Completions 路径：`/chat/completions`
- 官方模型 ID：`deepseek-flash`、`deepseek-v4-pro`
- API Key：`DEEPSEEK_API_KEY`
- 官方文档：<https://api-docs.deepseek.com/>、
  <https://api-docs.deepseek.com/guides/thinking_mode/>、
  <https://api-docs.deepseek.com/quick_start/error_codes>

实现：

```python
ChatOpenAI(
    model=profile.model_name,          # 默认 deepseek-flash
    api_key=...,
    base_url="https://api.deepseek.com",
    temperature=...,
    timeout=...,
    streaming=True,
    use_responses_api=False,
    reasoning_effort="none",          # 关闭 thinking
)
```

参数说明：

- `max_output_tokens` 通过 `extra_body={"max_tokens": ...}` 发送，匹配 DeepSeek
  Chat Completions 文档；上限 393216；
- `temperature` 在关闭 thinking 后按官方文档生效；
- 当前 **不暴露** `thinking` / `reasoning_effort` UI；
- 当前默认关闭 thinking：DeepSeek 文档说明 thinking + tools 需要把
  `reasoning_content` 在后续请求中完整回传；本仓库尚未验证 LangChain 是否满足
  该协议，因此不声称 DeepSeek thinking/tool-call 组合已经可用；
- `deepseek-v4-pro` 可通过 Model ID 手动输入，但未作为默认模型验证。

**已验证**：本机 loopback OpenAI-compatible HTTP 测试验证了 URL、Authorization
存在、请求 model、`reasoning_effort=none`、`max_tokens` 和响应解析。
**未验证**：真实 DeepSeek 服务、真实 API Key、真实工具调用、thinking 模式。

## 连接测试

`/model test`：

- 校验 profile；
- 从 Credential Manager 读取 key；
- 真正创建 `ChatOpenAI`；
- 调用 `invoke("Reply with exactly: OK")`，发生真实网络请求；
- 按认证失败、余额不足（402）、模型不存在、参数错误（400/422）、限流（429）、
  超时、连接失败、服务端错误分类；
- 错误文本经过 `redact_text`，不显示 key；
- 不把“创建对象成功”称为连接成功。

测试使用 fake model 验证成功/失败/超时路径，并用本机 loopback HTTP 验证了
DeepSeek 请求构造；真实 DeepSeek 连接未在本环境执行。

## 模型参数映射

当前实现 `openai` / `openai-compatible` / `deepseek`（`langchain-openai`）：

```text
temperature            -> ChatOpenAI(temperature=...)
max_output_tokens      -> OpenAI/ChatOpenAI(max_completion_tokens=...)
                          DeepSeek: extra_body.max_tokens
timeout_s              -> ChatOpenAI(timeout=...)
base_url               -> ChatOpenAI(base_url=...)
API key                 -> ChatOpenAI(api_key=...)
```

DeepSeek 的 `reasoning_effort=none` 是固定策略，不暴露 thinking 开关。
不同 provider/模型可能不支持相同参数；DeepSeek 的上限和 thinking 约束已显式校验，
不会静默伪造成功。`max_output_tokens` 留空表示不传。

## 旧明文配置

如果配置 profile 中出现 `api_key` 或 `key` 字段，`ModelConfigStore.load()` 会拒绝读取，
错误类型 `legacy_plaintext_secret`，不会自动删除文件。备份后手动移除该字段，再通过
`/settings` 重新录入密钥。

## 已知限制

- 未实现模型列表发现；模型 ID 手输；
- 只支持已安装的 OpenAI/OpenAI-compatible adapter；
- Windows Credential Manager 不是跨用户/跨恶意软件隔离；
- 未实现从旧明文配置自动迁移；
- 真实 provider 连接测试未执行；
- `max_completion_tokens` 对某些兼容网关可能不被支持，会由 provider 报错；
- 非 Windows 环境没有可用凭据后端，普通配置可读但不能安全保存新 key。
