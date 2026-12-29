# 模型能力目录

AI Switch 将模型能力集中表示在 `core.endpoints.model_capability_record()`。聊天目标、模型目录、配置同步的端点选择和公共网关都以同一套端点/能力判定为基础。

## 能力来源

每个能力值都带有 `supported` 和 `source`：

| 来源 | 含义 | 是否可作为显式请求路由依据 |
| --- | --- | --- |
| `metadata` | 供应商模型清单或 Key 的 `model_metadata` 中的明确声明 | 可以 |
| `endpoint_probe` | 当前模型和具体 API 端点的近期成功探测 | 可以用于该端点 |
| `family` | 模型 ID 系列推断，例如视觉模型命名 | 仅用于界面提示和目录展示 |
| `inference` | 根据模型模态推断的默认输入/输出 | 仅用于界面提示和目录展示 |
| `unknown` | 没有声明或证据 | 不可以 |

旧 Key 仍可使用字符串模型清单。需要保存供应商声明时，可以在 Key 上增加以下兼容字段，不需要迁移旧数据：

```json
{
  "models": ["vision-model"],
  "model_metadata": {
    "vision-model": {
      "input_modalities": ["text", "image"],
      "output_modalities": ["text"],
      "tool_calling": true,
      "structured_output": true,
      "streaming": true,
      "context_window": 128000,
      "max_output_tokens": 4096
    }
  }
}
```

支持的输入模态为 `text`、`image`、`video`、`audio` 和 `document`。能力声明没有出现在供应商清单时，名称推断不会被提升为已验证声明。库存刷新删除模型时，会同时清理该模型的 `model_metadata`、健康和端点状态。

## 直连同步的思考等级

OpenCode 的可选档位来自 V2 `providers.<供应商>.models.<模型>.capabilities.reasoning`。同步和复制配置都使用上游模型 ID，显示别名不参与判断。Kimi Code 写入 `support_efforts`，关闭档 `none` 单独映射到 `off_effort`，不把 `minimal` 当作 `low`。同步不指定默认强度。

点击 Key 的模型数量打开列表，再点击模型名称或旁边的复制图标，即可复制上游模型 ID。用键盘选中模型名称后也可按 Enter 或空格复制。

在 Key 行的「更多」菜单里复制整份配置。多协议 Key 会按协议拆成多个同级条目。要单独复制某个模型，点击 Key 的模型数量，在目标模型那一行选择版本。每个模型都有独立的供应商 ID，可以把同一个 Key 的多个模型分别粘贴到一起。单独复制包含该模型的上游 ID、已保存的显示别名、连接地址、密钥和请求头，独立于同步勾选。没有兼容端点时会提示原因。

自定义 Key 的条目粘贴到 `opencode.jsonc` 对应的对象内，与已有条目用逗号隔开。

| 复制按钮 | 粘贴位置 | 连接字段 | 模型字段 |
| --- | --- | --- | --- |
| 复制 OpenCode 旧版配置 | `provider` | `npm`、`options` | `id`、`reasoning` 和按协议生成的 `variants` 对象 |
| 复制 OpenCode V2 配置 | `providers` | `package`、`settings` | `modelID`、`capabilities.reasoning` |

旧版会合并客户端默认档位，`disabled: true` 用于隐藏该模型没有开放的默认档位。内置供应商的模型由 OpenCode 目录管理，两个版本和各模型共用一份 `auth.json` 认证。复制得到完整的认证对象，已有其他认证时请合并对应条目。

如果中转站只开放部分档位，可以在对应 Key 的 `model_metadata` 里按模型声明，例如：

```json
{
  "model_metadata": {
    "custom-reasoner": {"reasoning": {"supported": true, "effort": ["low", "high", "max"]}},
    "plain-chat": {"reasoning": {"supported": false}}
  }
}
```

供应商禁用思考时不提供档位。否则优先读取手动声明和当前库存的明确档位；已有模型清单请求会提取支持的等级，刷新失败保留旧声明。缺少声明时，`core/model_efforts.py` 使用 [models.dev V2 目录](https://models.dev/experimental/v2.0/api.json) 的离线型号表，未知型号交给客户端处理。该表只用于配置可选项，不代表特定中转站已经通过实测，也不参与网关路由。参见 [OpenCode 模型配置](https://opencode.ai/v2/docs/models#variants) 和 [Kimi Code 配置](https://www.kimi.com/code/docs/kimi-code-cli/configuration/config-files.html)。

## 请求匹配

普通文本请求保持旧路由行为。公共网关发现以下显式要求时会检查能力目录：

- 消息包含图片、视频、音频或文件输入
- 请求带 `tools` / `functions`
- `response_format.type` 为 `json_object` 或 `json_schema`

只有 `metadata` 或近期专门探测证据可以满足显式能力要求；`family`、`inference` 和缺失值会返回 `unknown`，该成员不会被选作本次请求的路由。错误会沿用网关的无可用路由响应，不会把请求静默降级到不支持的模型。

## 探测与过期

端点探测仍保存在 Key 的 `endpoint_capabilities[model]` 中。`detected`、`selected`、`classified` 和 `checks` 保持旧格式；近期健康的 `checks` 才进入能力记录的 `endpoints.verified`。超过模型健康 TTL 的检查只保留历史数据，不再标记为当前验证。

相关接口：

- `GET /api/models/catalog` 返回模型聚合能力和各来源 Key 的 `capability_sources`
- `GET /api/chat/targets` 返回每个目标模型的 `capabilities`
- `GET /api/vendors/<vendor>/keys/<key>/models/<model>/endpoints` 返回 `capability_record`

### HTTPS probe certificates

Provider probes verify TLS certificates by default. For a private CA, set `REQUESTS_CA_BUNDLE` to the path of a trusted PEM CA bundle in the service environment and restart AI Switch. Include public roots when also using public providers.
