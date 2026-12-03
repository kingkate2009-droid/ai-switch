# 真实供应商兼容性矩阵

本矩阵描述 AI Switch 当前代码支持的供应商预设、协议入口、媒体能力和验证状态。它把“代码可以尝试该路径”和“该供应商已经真实通过”分开记录。

## 证据等级

| 等级 | 含义 |
| --- | --- |
| 模拟通过 | 隔离测试、mock upstream 或本地 loopback 通过；不证明真实供应商兼容。 |
| 真实通过 | 使用实际供应商 Key 完成过指定请求，并保存脱敏请求/响应结构、状态码、模型和时间证据。 |
| 真实失败 | 使用实际供应商请求得到可追溯失败；只说明该目标/协议/模型组合失败，不推导整个供应商不可用。 |
| 未验证 | 没有足够的真实请求证据，不能标记为通过或失败。 |

当前仓库的协议、错误分类、流式处理、Token 读取、图片/视频任务和 Range 内容代理均有模拟或 loopback 覆盖。它们统一记为“模拟通过”。没有任何供应商生成请求被本轮发起，也没有真实通过项。

## 预设矩阵

“基线协议”是预设健康探针首先尝试的协议；模型级检测可能为同一 Key 记录额外的 Responses、Messages、Gemini 或媒体能力。除非另有说明，OpenAI-compatible 预设的 Responses、图片、视频、音频和翻译都必须以具体模型的成功端点检测为准。

| 预设 | 认证/基线协议 | 特殊路径或边界 | 真实状态 | 当前证据 |
| --- | --- | --- | --- | --- |
| OpenAI | Bearer / Chat Completions | Responses、Images、Videos、Audio 按模型检测 | 未验证 | 协议模拟通过 |
| Anthropic | `x-api-key` / Messages | 不使用 OpenAI Chat 路径 | 未验证 | Messages 模拟通过 |
| Google Gemini | query key / Gemini `generateContent` | Gemini 原生请求/响应；非 OpenAI 路径 | 未验证 | Gemini 模拟通过 |
| DeepSeek | Bearer / OpenAI Chat | Responses 需单独检测 | 未验证 | 本次发行未对真实供应商发起生成请求 |
| OpenRouter | Bearer / OpenAI Chat | 上游模型 ID 和能力由路由器决定 | 未验证 | Chat 模拟通过 |
| Groq | Bearer / OpenAI Chat | 具体模型和速率限制需实测 | 未验证 | Chat 模拟通过 |
| Together AI | Bearer / OpenAI Chat | 具体模型需实测 | 未验证 | Chat 模拟通过 |
| xAI (Grok) | Bearer / OpenAI Chat | 具体模型需实测 | 未验证 | Chat 模拟通过 |
| Perplexity | Bearer / OpenAI Chat | 具体模型需实测 | 未验证 | Chat 模拟通过 |
| Mistral AI | Bearer / OpenAI Chat | 具体模型需实测 | 未验证 | Chat 模拟通过 |
| Cohere | Bearer / OpenAI Chat | OpenAI-compatible 入口需实测 | 未验证 | Chat 模拟通过 |
| Moonshot AI (Kimi) | Bearer / OpenAI Chat | 具体模型需实测 | 未验证 | Chat 模拟通过 |
| Kimi Code | Bearer / OpenAI Chat | coding base URL；模型需实测 | 未验证 | Chat 模拟通过 |
| Z.AI (GLM / Zhipu) | Bearer / OpenAI Chat | 具体模型需实测 | 未验证 | Chat 模拟通过 |
| MiniMax | Bearer / OpenAI Chat | 具体模型需实测 | 未验证 | Chat 模拟通过 |
| Alibaba (Qwen) | Bearer / OpenAI Chat | DashScope compatible-mode；模型需实测 | 未验证 | Chat 模拟通过 |
| Volcengine Ark · Coding Plan | Bearer / OpenAI Chat | `/api/coding/v3` 和 coding 模型候选独立处理 | 未验证 | Chat 模拟通过 |
| Volcengine Ark · Pay-as-you-go | Bearer / OpenAI Chat | `/api/v3`；endpoint ID/模型需实测 | 未验证 | Chat 模拟通过 |
| Volcengine Ark · Coding Plan (Claude Code) | `x-api-key` / Anthropic Messages | `/api/coding`；coding 模型候选独立处理 | 未验证 | Messages 模拟通过 |
| Volcengine Ark · Pay-as-you-go (Claude Code) | `x-api-key` / Anthropic Messages | `/api/compatible`；模型需实测 | 未验证 | Messages 模拟通过 |
| Free.ai | Bearer / Chat Completions | `/v1/chat/`、`/v1/image/generate/`；只暴露 Chat 和 Image，不暴露 Responses/Messages/Video/Audio/Translation | 未验证 | Free.ai wire mock 通过 |
| Fireworks AI | Bearer / OpenAI Chat | 具体模型需实测 | 未验证 | Chat 模拟通过 |
| StepFun (Step) | Bearer / OpenAI Chat | 具体模型需实测 | 未验证 | Chat 模拟通过 |
| DeepInfra | Bearer / OpenAI Chat | `/v1/openai`；具体模型需实测 | 未验证 | Chat 模拟通过 |
| Cerebras | Bearer / OpenAI Chat | 具体模型需实测 | 未验证 | Chat 模拟通过 |
| Novita AI | Bearer / OpenAI Chat | `/v3/openai`；具体模型需实测 | 未验证 | Chat 模拟通过 |
| Venice AI | Bearer / OpenAI Chat | `/api/v1`；具体模型需实测 | 未验证 | Chat 模拟通过 |
| 01.AI (Yi) | Bearer / OpenAI Chat | 具体模型需实测 | 未验证 | Chat 模拟通过 |
| Ollama | Bearer / OpenAI Chat | 本地 `localhost:11434`；不属于云供应商验收 | 未验证 | 本地路径逻辑模拟通过 |
| Baidu Qianfan | Bearer / OpenAI Chat | `/v2`；具体模型和认证需实测 | 未验证 | Chat 模拟通过 |
| Xiaomi Token Plan | `api-key` / OpenAI Chat | 认证头不同于 Bearer；模型需实测 | 未验证 | api-key 分支模拟通过 |

## 能力验收单元

真实验收不能只请求 `/models`。对一个已授权的供应商/Key/模型组合，至少需要记录以下独立结果：

| 单元 | 最小请求 | 必须记录 |
| --- | --- | --- |
| Chat 非流式 | 一条短文本，`stream=false` | HTTP 状态、响应 shape、请求模型、返回模型、finish reason、usage |
| Chat 流式 | 一条短文本，`stream=true` | 首事件、增量事件、结束事件、连接关闭、usage 是否在尾事件出现 |
| Responses | 一条短文本，Responses 请求体 | SSE 或 JSON 事件、最终状态、output/text、usage |
| Anthropic Messages | 一条短文本，Messages 请求体 | content block、`message_stop`、usage、错误 shape |
| Gemini | `generateContent` 短文本 | candidates/parts、finish reason、usage metadata、错误 shape |
| 工具调用 | 无副作用的 `get_status` 工具声明 | tool call id、参数 JSON、后续 tool result、结束事件；没有工具能力则记为未支持 |
| 图片 | 最小低分辨率图片请求 | `data[].url` 或 base64、MIME、实际响应结构；必须单独确认是否计费 |
| 视频 | 最小允许时长任务 | 创建响应 ID、状态查询、完成内容、Range 下载；创建超时不得盲目重试 |
| 音频/翻译 | 最小合成或本地短音频 | MIME/字节或转写文本、错误结构、使用量 |

## 授权后的执行顺序

在获得授权后，先用只读计划生成器确认目标、协议和预计调用数。它不读取 Key、不访问 SQLite、不打开网络连接：

```bash
python scripts/provider_matrix_plan.py \
  --provider openai \
  --model YOUR_AUTHORIZED_MODEL \
  --operations chat,stream,tools
```

计划输出 `real_execution=false`、`network_requests_made=0` 和空白证据模板。只有在用户明确允许真实调用后，才由执行流程填充证据；计划文件不应包含 Key、完整提示词、原始响应或完整错误正文。

1. 先用已明确授权的 Key 做一次 `/models` 或等价清单读取；不要把清单成功当成生成成功。
2. 从清单中选择一个用户指定且价格/额度明确的模型，先做一次非流式 Chat；只在结果明确后做流式、Responses 或工具调用。
3. 图片、音频和视频单独确认额度与计费，再逐类执行一次最小请求。视频只使用能接受任务费用的目标，并保存任务 ID、轮询和内容证据。
4. 每个组合最多保留一条最小成功样本和必要错误样本；响应正文、Key、完整提示词和签名 URL 不进入仓库。
5. 失败按目标、模型、协议和状态码记录；不能把 401、404、模型不存在或 WAF 页面改写成“供应商不兼容”。

## 当前结论

- 已完成的是代码与本地测试兼容性，不是真实供应商兼容性。
- 当前没有可标记为“真实通过”的供应商/协议/媒体组合。
- 本次发行不包含任何真实供应商请求、凭证、供应商调用成本或会话级证据；真实验证需按授权和预算单独进行。
