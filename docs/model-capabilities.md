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
