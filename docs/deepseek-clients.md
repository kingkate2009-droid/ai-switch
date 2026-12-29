# DeepSeek 客户端直连配置

这两个适配器只更新预先创建的路由。首次同步前，先在客户端准备专用路由，确认该路由的服务地址对应同一供应商。CLI 检测成功不代表已经完成绑定。已有个人路由请勿使用下述保留名称；取消同步会清理对应的受管路由。

## Harness

依据 [Harness 原生 profile 样例](https://github.com/deepseek-ai/deepseek-harness/blob/5cbf6b8d614020bb10f4c1343b0f26c61a40767f/apps/web/tests/models-settings-deployment.e2e.ts) 和 [pi-ai 配置](https://github.com/deepseek-ai/deepseek-harness/blob/5cbf6b8d614020bb10f4c1343b0f26c61a40767f/packages/llm/llm-pi-ai/src/config.ts)。AI Switch 默认定位 `~/.dsh/profiles/web/cordis.patch.yml`，启动服务时可用 `DSH_HOME`、`DSH_PROFILE` 指定。根节点是 YAML 列表，在 `id: llm-pi-ai` 的 `config.providers` 下预建 `ai-switch-<pair>`。同一 Key 有多个协议时，首个协议使用该名称，其余追加 `-openai_chat`、`-openai_responses` 或 `-anthropic_messages`。

通过 Harness 绑定自己的凭据，路由必须有非空的 `apiKeyEnv` 引用。AI Switch 不推断引用、不读写 Harness 凭据库，不把库存 Key 写入 Harness。同步更新 `displayName`、`baseURL`、`api`、`models`（原始 ID 与显示别名）和 `headers`。其他配置层可能覆盖当前 profile。

## DeepSeek TUI / Codewhale

依据 [0.10.6 配置说明](https://github.com/Hmbown/DeepSeek-TUI/blob/903acff1fe8d210c579e01a2179522db15cbb155/docs/CONFIGURATION.md) 及 [ProviderConfigToml](https://github.com/Hmbown/DeepSeek-TUI/blob/903acff1fe8d210c579e01a2179522db15cbb155/crates/config/src/provider_toml.rs)。优先 `CODEWHALE_CONFIG_PATH`，其次 `DEEPSEEK_CONFIG_PATH`，默认检查 `~/.codewhale/config.toml` 及旧路径 `~/.deepseek/config.toml`。

预建 `[providers.ai-switch-<pair>-<base>]`，仅适用于默认 Chat Completions 传输。保留 `api_key_env` 或钥匙串引用；普通直连表会写入库存的 `api_key`，须保护文件权限。同步 `kind`、`base_url`、`http_headers` 和单一 `model`；若原默认模型仍可用则保留，否则选择首个可同步模型的真实 ID。顶层 `provider` 由用户选择。显式设置其他认证或 wire 的表跳过更新。

两个名称中的 `pair` 与 `base` 分别由 `backends._coding_models.catalog_id` 对供应商 ID、Key ID（均为字符串）及 Chat API 根地址计算。示例：

```python
from backends._coding_models import catalog_id
pair = catalog_id('1', '2')
base = catalog_id('https://example.invalid/v1')
print(f'ai-switch-{pair}', f'ai-switch-{pair}-{base}')
```

验收范围为临时配置落盘、重读、幂等与清理。自定义请求头受原生客户端保留字段约束。
