# 智能下游网关

在「下游路由」页面管理模型组合、冷却状态和请求记录。复用现有下游 Key 的权限和供应商清单。

## 使用

1. 创建下游 Key，选择允许的模型和接口，重建路由。
2. 在页面下方「智能下游网关」新建组合，例如管理名称 `coding-main`；可另填客户端模型 ID，例如 `coding-main-fast`。
3. 选择所属下游 Key、请求协议，搜索供应商 / Key / 模型添加成员；上下按钮调整优先级。
4. 配置策略、最大尝试次数（1–8，默认 3）和时间预算（5–180 秒，默认 60）。
5. 客户端使用 `http://127.0.0.1:8787/v1`、该下游 Key 的凭证，以及组合的客户端模型 ID 作为 `model`。

也可直接打开「对话」，在供应商 / Key / 模型组合选择框中选择组合。聊天页复用上述下游路由范围、能力要求、调度、冷却、协议转换和截止时间；凭证由服务端读取，浏览器仅提交组合 ID。回复和本地历史显示请求模型、实际供应商/Key/模型、回退原因及脱敏请求详情。文本/代码/图片附件与多轮继续沿用聊天流程；携带图片只匹配声明或近期验证图片能力的授权成员。详情见 [对话测试](chat.md)。

```sh
curl http://127.0.0.1:8787/v1/chat/completions \
  -H 'Authorization: Bearer YOUR_DOWNSTREAM_KEY' \
  -H 'Content-Type: application/json' \
  -H 'X-AI-Switch-Session: project-session-1' \
  -d '{"model":"coding-main","messages":[{"role":"user","content":"你好"}],"stream":true}'
```

`GET /v1/models` 返回下游 Key 的真实模型和当前有可用成员的组合客户端模型 ID。管理名称和客户端模型 ID 在所属下游 Key 内均唯一，且不能覆盖真实模型 ID；客户端模型 ID 只标识路由组合，不是上游模型。切换成员时仅将请求的 `model` 替换为该成员的真实 ID，其他协议字段原样传递。旧组合没有 `client_model` 字段时，客户端模型 ID 自动回退为管理名称。

支持 `/v1/chat/completions`、`/v1/responses`、`/v1/messages`，以及 `/api/v1/` 对应路径。Gemini 原生入口为 `/v1beta/models/<model>:generateContent` 和 `:streamGenerateContent`，也接受 `/v1/models/` 兼容路径；Gemini 使用 `x-goog-api-key` 或 `key` 查询参数携带下游 Key。公共接口使用下游 Key 认证，管理接口沿用管理员认证和只读限制。已启用只读时，所有这些生成入口均拒绝请求。

## 同步到工具

### 跨工具配置方案

在「后端引擎 → 跨工具配置方案」给已安装且启用同步的工具各选一个可用组合。留空的工具不参与。输入名称保存后，点「预览」核对客户端模型、协议、本机地址及下游引用，再确认写入。配置保存后重载相应工具或新建会话。这里管理本机网关选择，与设置页的工作区档案不同。

同一批工具可以在多个方案间切换。「预览恢复原配置」以首次切换前的同步模式为准，复用各适配器的字段恢复记录和本地备份。更换工具集合或单独编辑同步模式前请先恢复。预览后文件变化、方案版本过期或同步正在执行时，请重新打开面板再预览。切换失败时会尝试逆序恢复；若提示上次操作未完成，请排除文件或工具异常后从面板恢复。重新启用原网关方案需要原组合仍可用。原为直接模式的工具可在新组合撤权后恢复。

管理接口 `GET /api/tool-profiles` 列出方案、工具和版本；`POST` 支持 `save / preview / apply / delete`。写入要求匹配的 `revision`、预览返回的 `token` 及 `confirmed: true`。恢复使用 `id: null`。预览只返回下游引用；应用时客户端文件及其备份可能含凭据，请保护本机文件权限。

打开「工具」→ 工具详情 → 同步配置，将「连接来源」改为「AI Switch 网关模型组合」，填写网关服务地址（如 `http://127.0.0.1:8787`，不要包含 `/v1`），勾选组合并选择默认组合。组合旁显示协议与所属下游 Key 名称；只提供该工具支持且当前有授权候选的组合。先预览地址、模型和凭证引用，再保存。凭证明文只在服务端写入工具配置时读取，浏览器无需输入或接收它。

| 工具 | 组合协议 | 选择范围 |
| --- | --- | --- |
| OpenClaw | Chat Completions、Responses、Anthropic Messages、Gemini | 多个组合、一个默认组合 |
| OpenCode V2 | Chat Completions、Responses、Anthropic Messages、Gemini | 多个组合、一个默认组合 |
| Codex CLI | Responses | 一个组合 |
| Claude Code | Anthropic Messages | 一个组合；Opus/Sonnet/Haiku 默认模型均使用该组合 |
| Aider | Chat Completions | 一个组合；主模型、弱模型和编辑模型统一使用该组合 |
| Qwen Code | Chat Completions、Responses、Anthropic Messages、Gemini | 一个组合；独立 provider 与凭证变量 |
| Kimi Code | Chat Completions、Responses、Anthropic Messages、Gemini | 多个组合、一个默认组合；要求所有成员有声明窗口 |
| Continue | Chat Completions、Anthropic Messages | 一个组合；写入用户级 `config.yaml` 模型 |
| Hermes Agent | Chat Completions、Responses、Anthropic Messages | 一个组合；`config.yaml` 主模型引用专用 `.env` 凭证 |
| Grok Build（Grok CLI） | Chat Completions、Responses、Anthropic Messages | 多个组合、一个默认组合；写入 `$GROK_HOME/config.toml` 的官方 BYOK 模型 |
| GitHub Copilot CLI | Chat Completions、Responses、Anthropic Messages | 一个组合；官方 `providers.json` provider/model 加 `settings.json` 默认模型 |
| WorkBuddy Code CLI | Chat Completions、Responses | 一个组合；用户级 `~/.codebuddy/models.json` 官方模型条目 |
| Cline（已初始化的共享 v1 provider store） | Chat Completions | 一个组合；客户端模型别名写入专用 provider，切回 direct 恢复原选择 |
| Goose（文件凭证模式） | Chat Completions | 一个组合；客户端别名写入独立 provider，凭证写入 `secrets.yaml` 专用字段 |
| ZCode（个人模型配置 v1） | Chat Completions、Responses、Anthropic Messages | 单个目标；写入专用 provider 及新会话的默认模型 |
| Antigravity CLI（POSIX 独立启动） | Gemini Generate | 单个目标，HTTPS 网关；仅显式启动的会话读取下游 Key |

OpenCode V2 使用 `providers / package / settings` 配置；OpenClaw 同步主配置和 agent 的凭证/模型文件。Continue 按官方 YAML schema 增加一个命名模型，通过模型级 `apiBase` 和 `requestOptions.headers` 指向网关；OpenAI-compatible 使用 Bearer，Anthropic Messages 使用 `x-api-key` 和 `anthropic-version`。只管理名称前缀为 `AI Switch Gateway · ` 的模型，并保留其它模型。Hermes 按官方主模型配置写入 `provider: custom`、网关 `base_url`、模型 `default`、`api_mode` 和 `key_env`，专用 `AI_SWITCH_GATEWAY_KEY` 写入 `~/.hermes/.env`；direct 模式按字段恢复原模型设置和原变量。

Goose：仅适用于用户已经选择文件凭证的安装。退出 Goose，在相同配置目录下确认 `config.yaml` 已有 `GOOSE_DISABLE_KEYRING: true`、`providers` 映射及同目录的 `secrets.yaml`。仅有旧凭证文件或临时环境变量不算授权切换存储方式。若使用 `GOOSE_PATH_ROOT`，两个进程须指向同一绝对路径，配置位于其 `config/` 下；启动 Goose 时不要用环境变量覆盖 provider、模型或专用 Key。

同步生成 `custom_providers/custom_aiswitch_gateway.json`，使用静态模型列表；`active_provider` 和对应 `providers` 条目选中它。下游 Key 写入 `secrets.yaml` 的 `CUSTOM_AISWITCH_GATEWAY_API_KEY`。首次存在同名文件或凭证时停止；切回 direct 恢复选择、移除托管文件和专用凭证，其他 provider、Key 和扩展设置保留。备份可能含有旧凭证，按私有文件保存。配置的读者契约见 [Goose 配置说明](https://goose-docs.ai/docs/guides/config-files)、[声明式 provider 格式](https://github.com/block/goose/blob/ca949ba94c0d59679c7e7eeccfaa277076e5b9e9/crates/oi-kit-providers/src/declarative.rs)和[文件凭证选择逻辑](https://github.com/block/goose/blob/ca949ba94c0d59679c7e7eeccfaa277076e5b9e9/crates/goose/src/config/base.rs)。

TRAE 官方只确认 Settings > Models 的 custom model 表单与 OpenAI/Anthropic 协议字段，没有确认外部持久化 schema 或恢复契约；`backends/trae_work.py` 的托管清单是 AI Switch 自定义格式。

**TraeWork 桌面端手填预览**：在项目目录运行以下命令，把示例参数替换成实际的下游 Key **编号**和组合的客户端模型 ID（也可以是已授权的单模型 ID）：

```sh
python -m core.trae_work_preview --downstream-id KEY_ID --model CLIENT_MODEL --protocol openai_chat
```

网关不在本机默认端口时，用 `--origin` 指定不含 `/v1` 的网关地址。命令检查当前授权，输出 API 格式、完整请求 URL、模型 ID、展示名和凭证引用。在桌面端「设置 → 模型 → 自定义模型」开启「完整 URL」并按输出填表；密钥框需要对应的下游 Key，不能填 `downstream:…` 引用。Anthropic 使用 `--protocol anthropic_messages`。生成预览不会提交表单；按[官方桌面说明](https://docs.trae.cn/work_models)，在客户端点击「添加模型」会发起验证请求。该说明未提供可由外部程序读写并恢复的模型文件格式。

**Antigravity CLI**：使用官方安装路径 `~/.local/bin/agy` 和独立 HOME。先创建 `~/.ai-switch/antigravity-home/.gemini/antigravity-cli/settings.json`，初始内容为 `{"modelProvider":"gemini","customModelsConfig":{"customModels":{}}}`。目录和文件应由本人拥有且仅本人可写；此 profile 有自己的会话、权限与沙箱设置，需要的策略请在此单独配置。不要链接到个人配置。退出专用会话后，在同步页选择 HTTPS 网关和单个 Gemini 目标（客户端模型 ID 不带路径），保存后从可信的 AI Switch 安装目录运行 `python -m core.antigravity_launch`。默认的 HTTP 8787 地址不适用；须有已配置的 HTTPS 入口。

同步只登记 `customModelsConfig.customModels.aiswitch-gateway`，不启动进程。启动器重新校验所选模型、文件与下游授权，并将下游 Key 和主机名分别传给新进程的 `GEMINI_API_KEY`、`GOOGLE_GEMINI_BASE_URL`，以 `--model aiswitch-gateway` 启动。Key 不进入设置、备份、命令行参数或 shell profile。切回直连后专用启动器拒绝新会话；已有会话需退出。直接运行 `agy` 使用普通 HOME。格式依据：[v1 设置 schema](https://antigravity.google/schemas/v1/settings.json)、[官方认证说明](https://antigravity.google/docs/cli/install)、[CLI 参数](https://antigravity.google/docs/cli/reference)。[AmSC 使用说明](https://docs.amsc.energy.gov/client-applications/coding-tools/antigravity) 描述了独立 HOME 的启动方式。

**不创建组合时**：在工具同步页选择「AI Switch 网关 · 已授权单模型」，选择下游 Key、输入路由中的完整模型 ID，再选客户端协议。输入框按所选 Key 搜索，最多提示 100 个匹配 ID；也可输入完整 ID。预览、保存和同步时检查当前授权及是否有支持该协议的可用成员。该模式只选一个模型，不固定某个上游供应商；工具使用下游 Key，公共入口按当时的授权与路由处理请求。删除该模型的全部路由后，已保存配置发出的请求也会被拒绝。

Qwen Code 使用当前版本的 `modelProviders / providerProtocol`、`envKey` 和 `security.auth.selectedType`；Responses 通过 `wireApi: responses` 选择。旧版不识别自定义 provider 时需升级。Kimi 使用原生 provider 类型和 `max_context_size`，按所有配置成员的最小声明窗口填写，包括暂时不健康的成员；任一成员缺失窗口声明，该组合不出现在 Kimi 的可选列表中。修改成员的窗口下限后需重新同步。配置写入前会验证 TOML 往返，避免丢失原有嵌套字段。

格式依据：[Aider OpenAI 兼容接口](https://aider.chat/docs/llms/openai-compat.html)、[Continue config.yaml](https://docs.continue.dev/reference)、[Qwen Code 模型配置](https://qwenlm.github.io/qwen-code-docs/en/users/configuration/model-providers/)及其[配置类型](https://github.com/QwenLM/qwen-code/blob/main/packages/core/src/models/types.ts)、[Kimi provider 类型与模型字段](https://kimi-cli.com/en/configuration/providers.html)。项目级配置、启动参数和外部环境变量可能覆盖用户级配置，实际优先级由各工具决定。

Continue 当前网关同步写 `~/.continue/config.yaml`（官方当前配置格式）；不会改写旧 `config.json`、工作区 `.continuerc.json` 或项目配置。Anthropic Messages 的 Continue 客户端认证头尚未通过真实工具运行验证，当前只验证生成的配置结构和本地网关。Hermes transport 字段依据官方 `api_mode` 名称映射，但尚未启动真实 Hermes 工具验证。

Grok Build（官方 `grok` CLI）网关同步写 `$GROK_HOME/config.toml`（默认 `~/.grok/config.toml`）中的每组合一个 `model.<id>` 条目，使用官方 `model`、`base_url`、`api_key`、`api_backend` 字段，并通过 `models.default` 指定默认组合。旧适配器维护的 `~/.grok-cli/.env` direct 路径不由网关模式覆盖；切回 direct 时只恢复 Grok Build TOML 中本功能拥有且未被手工修改的字段。官方配置也支持 `env_key`，但网关凭证由服务端按现有同步规则写入受保护的 0600 配置文件，以保持单文件、可回滚的组合配置。该路径依据 [Grok Build Settings](https://docs.x.ai/build/settings) 和 [Settings Reference](https://docs.x.ai/build/settings/reference)；尚未启动真实 Grok 工具执行生成。

GitHub Copilot CLI 网关同步写官方 `~/.copilot/providers.json`（可由 `COPILOT_HOME` 或 `COPILOT_PROVIDERS_CONFIG` 覆盖）中的一个托管 provider 和 model，并在 `settings.json` 的 `model` 写入 `provider/model` 默认选择。Chat Completions 使用 `type: openai`，Responses 额外写 `wireApi: responses`，Anthropic Messages 使用 `type: anthropic`。凭证明文保存在 providers 文件，文件与备份均设为 0600。用户已有 provider/model 保留；切回 direct 时恢复仍由本功能管理的字段，并保留启用后添加的用户条目。依据 [Copilot CLI BYOK](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-llm-models) 和 [配置目录](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-config-dir-reference)；尚未启动真实 Copilot CLI 生成。

WorkBuddy Code CLI 网关同步只针对官方用户级 `~/.codebuddy/models.json`，不把桌面端的独立模型设置当作同一格式。Chat Completions 写完整的 `/chat/completions` URL；Responses 写基础 URL并设置 `api: openai-responses`。模型条目使用真实上游模型 ID，并用 `vendor: AI Switch Gateway` 标记本功能拥有的条目；已有用户模型和 `availableModels` 保留，切回 direct 只恢复仍由本功能管理的字段。凭证明文按官方 CLI schema 写入模型文件并设置 `0600`。依据 [WorkBuddy CLI models.json](https://www.workbuddy.ai/docs/cli/models)、[CLI settings](https://www.workbuddy.ai/docs/cli/settings)；尚未启动真实 WorkBuddy CLI 生成。

Cline 依据[官方配置目录](https://docs.cline.bot/cli/configuration)、[v1 存储格式](https://github.com/cline/cline/blob/20b042723a14412f6c1e84230b008708534d6e8c/sdk/packages/core/src/types/provider-settings.ts)及[自定义 provider 注册逻辑](https://github.com/cline/cline/blob/20b042723a14412f6c1e84230b008708534d6e8c/sdk/packages/core/src/services/providers/local-provider-registry.ts)。先在 Cline 初始化 `~/.cline/data/settings/providers.json`，退出客户端后同步。工具写入 `providers.aiswitch-gateway` 和 `lastUsedProvider`；只选一个 Chat 组合。已有同名条目或手改托管条目时停止写入，备份和目标文件权限为 `0600`。旧版配置不作迁移。仅完成隔离配置验收。

Trae 核查来源：[TRAE custom models](https://docs.trae.ai/ide/models)。Antigravity 核查来源：[settings](https://antigravity.google/docs/settings/)、[CLI reference](https://antigravity.google/docs/cli/reference/)、[authentication](https://antigravity.google/docs/install/)。

组合客户端模型 ID 作为工具发送的模型 ID，网关仍将上游请求替换为授权成员的真实 ID。修改组合成员或优先级无需重写工具配置；修改管理名称、客户端模型 ID、所属下游 Key、协议或轮换凭证后需重新同步。工具配置保存后请重新加载工具或开启新会话，当前运行中的会话不保证热更新。OpenClaw 的默认 fallback 列表在网关模式下暂时清空，由网关负责所选组合的回退。Copilot CLI 和 WorkBuddy Code CLI 使用一个托管组合。

进入网关模式会保留已有直接供应商条目和直接同步筛选偏好；上游 Key 增删及直接供应商切换不会覆盖网关选择。工具未安装或同步被禁用时不写入；组合失效或路由权限撤销后拒绝新写入，已有配置发起请求仍受网关实时权限校验。强制同步不绕过这些检查。

每个发生变化的配置文件都会先生成同目录 `*.aiswitch-*.bak` 备份，权限为 `0600`；新写配置也设为 `0600`。本地 SQLite 的 `gateway_tool_sync_<tool>` 记录被管理字段的原值与最近写入值，可能含工具凭证，作为本机敏感状态保管，不包含在配置备份导出中。切回直接同步时，仅还原仍匹配本功能写入值的字段，保留其他手工修改，再执行已有直接同步流程；直接同步自身的管理规则仍生效。损坏的配置不会被空配置覆盖；跨文件部分失败会保留恢复记录，可重试或切回直接同步。备份不会自动清理。

管理 API：GET `/api/backends/<name>/gateway-sync` 返回可用组合与当前计划；POST 同一路径预览配置，不写工具文件。PUT `/api/backends/<name>/sync-config` 的 `gateway_sync` 接受 `mode`（`direct`/`gateway`）、`base_url`、`group_ids`、`default_group_id`；原有同步预览会包含同一计划。管理认证和只读限制沿用现有规则。从工具反向导入时跳过本机下游凭证，防止形成自引用上游。

## 调度与回退

### 插件中心与离线插件市场

从侧栏 **插件中心**（`#plugins`）可试运行、导入、查看已安装版本和组合授权，停用或回滚。它与下游路由里的离线插件市场共用目录。仅支持本地 JSON 默认参数清单。

使用记录从最近 500 条网关跟踪中筛选。`GET /api/gateway/plugins/usage` 返回时间、插件版本 ID、请求模型、请求状态和补齐的字段名。「未补参」表示插件参与了该次请求，但无需填入缺省参数。试运行不会产生网关跟踪。

在下游路由打开「离线插件市场」，粘贴 JSON 清单，检查内容和 SHA-256 后导入。导入后需选择 Chat 组合、核对权限和模型，再点启用。每组只启用一个版本，可停用或回到上一次有绑定的状态。示例：

```json
{"name":"local-writing","version":"1.0.0","permissions":["chat.default.temperature"],"defaults":{"temperature":0.4}}
```

支持 `temperature`（0–2）、`top_p`（0–1），权限按名称排序并与参数一一对应。只补请求缺少的字段，显式的 0 也保留。名称与版本唯一；改动内容须使用新版本。摘要用按键名排序的紧凑 JSON 计算，用于识别内容，不验证作者身份。授权固定组合、下游 ID、模型、包版本、权限和摘要；迁移组合后须重新绑定。停用可解除失效绑定。当前仅处理普通 Chat 组合，不支持 Fusion。只解释数据清单，不执行脚本或加载 npm 包。

导入前可以点「本地试运行」：输入框留空，示例插件会将 `{}` 补为 `{"temperature":0.4}`；若输入 `{"temperature":0}`，结果仍为 `{"temperature":0}`。试运行只接受 `temperature` 和 `top_p`，与正式请求共用补参函数，不写入目录、不调用模型。

管理接口 `GET /api/gateway/plugins` 返回本地目录和绑定；`POST` 带当前 `revision`，操作为 `inspect`、`preview`、`import`、`enable`、`disable`、`rollback`。`preview` 接收 `manifest` 和可选 `parameters`，返回 `before`、`after`、`fields`、`id` 和 `sha256`。同一版本不可覆盖。请求记录只存插件 ID、摘要和实际补齐的参数名。

### 本地联系方式脱敏（EXT-04）

在 Chat Completions 组合中勾选「本地脱敏邮箱和大陆手机号」（`mask_contacts: true`）。默认关闭。仅适用于通过该组合发送的纯文本 Chat 请求；不支持 Fusion、分段内容或附件。发送前将 JSON 字符串中的常见 ASCII 邮箱和大陆手机号替换成随机占位符，匹配规则见 `core/gateway_privacy.py`。不覆盖姓名、地址、编码或拆写的联系方式、数字字段、请求头及组合之外的直连请求。

映射仅在本次请求内存中保存。普通回答、流式正文及工具参数按字段恢复；流式按 choice 和工具索引独立处理分片。识别到非法标记、映射溢出或无法处理的请求时阻断；响应还原失败返回错误，流已开始则中止，禁止重发。跟踪只增加命中计数。原始客户端聊天记录仍遵循原存储规则。

### 本地意图路由（EXT-05）

Chat 组合选择「本地意图路由」（`strategy: intent`），为成员选择 `intent`（`translate` 翻译、`summary` 总结、`code` 编程、`general` 通用），填写 `intent_usd` 单请求累计报价上限，最多六位小数。按上述顺序匹配最后一条用户纯文本前 8192 字符的关键词，不额外调用模型。匹配成员优先，同类保持原顺序，无匹配按原顺序回退。授权、能力、健康、并发、冷却及每日预算仍然生效。与 Fusion 互斥。

按本地费率与上下文上限保守报价；每次尝试占用本次额度，失败也计入。未知报价或超限跳过该成员，无可用报价时返回 422。报价上限不代表供应商账单。请求详情的 `selection` 显示分类、排序理由、首选成员、累计预留微美元和上限；实际发送与跳过原因见 `attempts`。

### 媒体生成组合与视频任务

组合协议可选 `openai_images`、`openai_videos`、`openai_audio`，策略为优先级。下游 Key 须允许对应端点；成员须在其路由授权和启用模型清单内，支持相应接口。语音合成还要求库存显式声明文本输入和音频输出，通用 Audio 检测不能代替这两项声明。

客户端用下游 Bearer Key、组合对外模型名和 `Idempotency-Key` 提交单个 JSON 生成请求：`POST /v1/images/generations`（`prompt`，返回一项 URL 或 base64）、`POST /v1/videos`（`prompt`，返回网关任务 `id` 和状态）、`POST /v1/audio/speech`（`input`，返回音频字节）。每次新的生成意图使用独立的幂等键，同一请求重试必须使用原键。组内按实际上游模型 ID 发送，检查两层预算和并发名额；未知媒体费用不可通过 USD 限额。回退不重复扣请求数。

- SQLite 在发送前登记请求。相同键和内容的并发请求在首个请求未结束时返回 409；成功后重试返回原结果。同键不同内容返回 409。窗口为创建后 7 天，过期后不能依赖原键去重。图片/音频结果随回执保存在本机，单次响应上限 4 MiB；回执表达到 10,000 条或 256 MiB 结果容量时拒收新请求，不驱逐有效记录。过期记录在下次登记时清理，回执不随网关配置导出。
- 只有在发送前跳过不合格成员，或上游在 400/404/405/422/429 JSON 响应中明确返回 `{"error":{"task_created":false}}` 且无任务 ID 时，才可尝试下一成员。裸 429、5xx、超时、重定向和无法解析的成功响应都不能证明未接单。收到 `creation_unconfirmed` 或 worker 异常退出留下未决记录时，应先向原供应商核实，不要换幂等键重发。
- 视频状态 `GET /v1/videos/{id}`、内容 `GET /v1/videos/{id}/content`（MP4，最大 32 MiB）、取消 `POST /v1/videos/{id}/cancel`。后续操作按已保存的原任务 ID、供应商、地址、模型、Key 和请求头绑定，并复查当前授权。原配置失效时拒绝，不会转到下一成员。仅当管理员为原成员勾选其支持的 `POST videos/{id}/cancel` 契约时才发取消，返回供应商报告的状态。这里使用 OpenAI 兼容结构；非标准供应商及真实视频实测属于 MEDIA-01。

### 多模型并行回答与汇总（Fusion，实验）

在 Chat Completions 组合编辑器开启「允许客户端显式请求多模型汇总」，将尝试上限设为至少「回答成员数 + 1」。只有带 `aiswitch_fusion` 的公共 Chat Completions 请求使用此模式。示例请求体：

```json
{"model":"coding-main","messages":[{"role":"user","content":"比较这两种方案。"}],"aiswitch_fusion":{"answers":["alpha","beta"],"summary":"beta"}}
```

`model` 是组合对外的模型名；`answers` 选 2–4 个不同的上游模型 ID，`summary` 可复用其中一个。每个 ID 必须唯一匹配该组合下已授权、支持原生 Chat Completions 的成员。仅接受非流式纯文字消息。原始对话会分别发送给选定成员；汇总成员还会收到成功的候选回答。若有可用回答就尝试汇总，全部失败时不再调用。汇总失败返回错误，不把单个草稿当作最终答案。

一次 Fusion 计一个下游请求；每次实际回答和汇总都独立检查权限、组/Key 的费用预算、冷却和并发名额。不会额外重试。请求中途预算不足可能导致已取得回答但无法汇总，已发出的调用仍计量。超时或检测到断开即停止，并关闭在途连接；没有可读取客户端 socket 的 WSGI 部署依靠总截止时间收尾。关闭连接不保证供应商停止计费。

返回的 `aiswitch_fusion` 字段列出实际/计划调用数、成功回答数和估算总 USD；有调用缺少价格或用量时，总价为 `null`。在「请求记录」中可按请求 ID 查看每个子调用的独立编号、阶段、成员、状态、耗时、用量和估算费用。不保存问题、草稿或汇总正文。

回环配对实验（`tests/test_gateway_fusion.py`）：同一问题要求找出红、蓝两个标记，固定单模型覆盖 1/2，两个互补草稿汇总覆盖 2/2。按模拟用量和费率，调用数从 1 增至 3，估算费用从 20 增至 60 微美元。此结果验证信息合并与成本核算，不代表真实模型的质量提升。

### AI 辅助选模（实验）

在 Chat Completions 组合中选择此策略，再指定一个支持原生 Chat Completions 的成员作为决策模型。网关只把当前合格候选的序号、模型 ID、上下文窗口，以及输入类型、所需能力和消息条数交给决策模型。原始提示词、附件、会话标识与凭证不在决策消息中。

每个请求最多增加一次非流式调用，占用一次上游尝试名额，且必须为正式回答留下至少一次尝试。决策与正式回答共用请求数计数，各自申请并发名额和费用预留。决策时间上限为 2 秒与剩余总时间的四分之一中较短者。只接受候选序号和 0–1 的自报置信度；达到 0.75 才调整首选。其他候选顺序不变。超时、低置信度或无有效建议时按配置顺序调度；客户端断开则停止。正式调用前重新核验授权与所需能力。

有 `X-AI-Switch-Session` 时，30 分钟内优先复用同一组合、同一下游 Key 最近成功且仍合格的成员，不重复发起决策。请求详情显示决策是否发出、原因、耗时、置信度及按报告用量估算的额外 USD，未知费用显示为 `—`。

配对测试 `tests/test_gateway_advisor.py` 使用可重复的本地模拟负载：一个短对话和一个仅第二个成员能完成的多轮对话。两种策略均成功 2/2；静态优先级用了 3 次回答调用（含一次回退），模拟决策用了 2 次回答调用和 2 次决策调用。此例减少一次回答回退，但总调用多一次；并不测量真实模型的选模准确率。

### 每日请求和费用预算

在「智能网关 → 日预算」可为组合、下游 Key 分别设置请求数和估算 USD 上限；留空为不限，0 是有效上限。同时适用时，两层都须满足。面板显示本日已计入的请求、已计入或预留的费用以及下次重置时间（每日 UTC 00:00）。预算从启用时开始计量，不从历史 trace 追补；同日修改上限保留已有计数。预算设置包含在组合/下游配置备份内，日用量是当前实例的运行状态。

- 每个已放行的请求计一次，包括上游失败；同一请求的回退不重复扣请求数。只查询模型清单不扣额。下游 Key 的预算也适用于通过该 Key 直接请求真实模型或走组合。认证、模型能力和路由授权先于预算检查。
- 如设 USD 上限，每次上游尝试须在同一个 SQLite 事务中同时取得两层余量。对单候选生成，按本地输入/输出费率快照分别乘以供应商声明的上下文上限，向上取整到微美元后预留。只允许已知价；明确零价可用。缺少必要的上限、未知价、多份生成或非 Token 计价的媒体不能取得费用预留。纯请求数预算允许媒体并计一次请求。
- 成功且有完整输入/输出 Token 后，按预留时的费率结算，释放差额；流中断、用量缺失、上游失败或 worker 意外退出时保留预留至当日结束。回退要为下一次尝试单独预留。结算归属尝试放行的 UTC 日；旧日结算不会改动新日余量。USD 控制的是本地 Token 估算，依赖供应商正确声明上下文和用量，不含独立工具收费，也不是供应商账户余额或账单保证。账号余额未知不能据此当作免费。
- 没有可放行成员时，请求数或费用余额不足返回 HTTP 429 和 `Retry-After`；费用无法确定返回 422，须补充价格/能力信息或调整预算。`X-Budget-Reset` 给出 UTC 窗口结束的 Unix 时间。预算只跳过当前授权候选，不会自行选择组合外的免费模型。

- 优先级：按成员顺序尝试。
- 轮询：同机共享同一 SQLite 数据库的 worker 共同分配轮次；每次选择推进一次，失败后继续遍历。进程退出已分配的轮次不回退。候选集稳定时轮换首选成员，不保证各成员成功请求数相同。
- 会话保持：通过 `X-AI-Switch-Session` 标识会话，成功上游绑定 30 分钟；不提供标识则按优先级。数据库只记录会话哈希，按下游 Key 和组合隔离；绑定只在当前合格候选中生效。并发成功以最后提交的绑定为准。
- 未使用组合的真实模型请求也支持同模型多个 Key 的优先级回退，默认最多 3 个候选。
- 每次请求重新检查所属下游 Key 的路由、供应商及 Key 启用/归档状态、模型清单及协议。定时健康检测的失败结果按监控设置生效，跳过监控的 Key 保持原有语义。
- 普通文本请求保持原有路由；包含图片、视频、音频、文件、工具或 JSON 结构化输出要求时，会复用模型能力目录。只有供应商声明或近期专门探测能满足显式能力，名称系列推断不会被当作已验证能力。详见 [模型能力目录](model-capabilities.md)。

网关最多读取 64KiB 结构化错误体，将 HTTP 状态和 `code/type/status/message` 中的已知标记一起分类；不保存上游错误原文。冷却范围始终是供应商 + Key + 模型，不修改用户的启用状态。

| 错误类别 | 回退与冷却 |
| --- | --- |
| 参数错误 `invalid_request`；未识别的 413 `request_too_large` | 终止请求，不冷却；不通过删参数或降级能力来重试 |
| 明确上下文超长 `context_length`（400/413） | 不冷却；只尝试声明窗口大于失败模型的后续候选，跳过窗口更小、相等或未知的成员；失败模型窗口未知时停止 |
| 限流 `rate_limit`（429，或带限流标记的 401/403） | 回退，至少冷却 30 秒 |
| 额度耗尽 `quota_exhausted`（402，或带额度/账单标记的 403/429） | 回退，至少冷却 300 秒；Gemini 的 `RESOURCE_EXHAUSTED` 单独出现仍按限流处理 |
| 凭证 `credential`（其余 401/403） | 回退，至少冷却 300 秒 |
| 模型权限 `model_permission`（带模型权限标记的 401/403）；模型不可用 `model_unavailable`（404/405） | 回退，至少冷却 60 秒 |
| 暂时不可用（408/500/502/503/504）、连接/无效响应/空流 | 输出前允许回退，冷却 15 秒 |

`Retry-After` 支持秒或 HTTP 日期，不能缩短基础冷却，最长一天。上下文条件在后续其他可重试错误后继续生效；再次上下文超限会提高窗口门槛。跳过的成员记录为 `context_ineligible`，不消耗调用次数。更大的声明窗口不保证该请求一定容纳得下，网关不裁剪内容、不降低输出参数，也不把字符数当作精确 Token 数；备用仍须满足下游授权、图片/工具等能力和跨协议无损转换要求。

连接错误、输出前的空响应/无效响应允许尝试备用成员。每个成员只尝试一次；无版本前缀的上游在 404/405 时可补 `/v1`，这是同一成员的一次路径修正。DNS、连接、读取和备用尝试共享截止时间。连接最多 10 秒、单次读等待最多 30 秒，并受剩余预算限制；独立监控约每 50ms 检查截止时间并中断活动连接，持续心跳不会延长预算。域名解析在短进程内使用系统解析器，超时或取消会回收进程，IP 地址直接连接。尚未取得流前缀时超时返回 504；已取得 SSE 前缀时发送该前缀及 gateway_timeout 错误事件，记录 timeout 并停止回退。

同协议流式在首个有效文本、工具调用、推理或拒绝内容前进行有限预读：角色、心跳和半帧暂存，达到 64KiB 阈值（最多再含一个 4KiB 读取块）即开始原字节转发；读取受同一个总截止时间约束。预读阶段若遇到 EOF、只有 `[DONE]` 的空流或错误事件，可在客户端收到字节前回退。达到阈值后即使仍无答案也不会切换；结束时没有有效输出会记录 truncated 并发送错误事件。

流式读取保留完整终止帧的空行分隔符，随后结束读取并结算 usage 和 trace。聊天适配器在共享网关正常收尾后发送 `done`，不会把成功误记为取消；停止生成仍记录 cancelled。Chat Completions 的 finish_reason 后继续读取 usage 和 `[DONE]`。

**第一批上游字节一旦发给客户端就不再切换或重放**，包括角色事件、心跳等早于正文的字节。流传输失败或缺少正常结束标记会发送错误事件并记录 interrupted/truncated。本地 Werkzeug 明文连接断开会主动中断上游，包括响应头等待和半帧读取；取消记录为 cancelled，不冷却 Key 或尝试备用。其他 WSGI 或 TLS 客户端依赖服务器关闭响应的回调，截止时间仍保护上游；反向代理需要传播连接关闭。这里的取消是关闭网络连接，供应商是否停止计费由其自身决定。

## 跨协议适配

组合协议是客户端对外协议；成员可以使用另一个已验证的 Chat Completions、Responses、Anthropic Messages 或 Gemini `generateContent` 端点。请求先转换为统一的文本、图片和函数工具结构，再编码到成员协议；工具调用 ID、并行工具结果、结束原因和可用 usage 字段会保留。Gemini 上游由网关生成 `models/<id>:generateContent` 或 `:streamGenerateContent?alt=sse`，凭证只放在上游 `x-goog-api-key`。

同协议成员继续实时转发。跨协议流式请求会先在网关内有界读取并校验完整 JSON，然后生成目标协议的标准 SSE 生命周期，因此首字节延迟高于同协议成员，但不会在不完整转换时发送部分答案。推理签名/思维块、grounding/citation、非函数工具、多候选、Responses 不支持的 stop 等无法无损表达的字段会明确返回 400 或使该成员失配，不静默丢弃；图片 URL 不会由网关抓取，转换到 Gemini 只接受内联 base64 图片。成员尝试共享原有总截止时间，已经交付客户端的字节仍不重放。

## 请求记录

保存最近 500 条已结束的网关聊天请求，可搜索、按结果筛选、每页 25 条查看。记录包含请求 ID、所属下游 Key、请求模型、实际模型、每次尝试的 Key/模型/HTTP 状态/耗时/冷却时间、首次内容耗时、总耗时及上游提供的 Token。

**实验：压缩纯文本工具结果。** 在组合编辑器勾选后生效，默认关闭。连续完全相同的行可以用重复次数和原行表示；完全由简单相对路径组成的列表可以合并相邻的共同目录前缀，文件名仍按原顺序排列。仅当表示更短时采用。适用于 Chat 的 `tool.content`、Responses 的 `function_call_output.output` 和 Anthropic 非错误 `tool_result.content` 字符串。Gemini 结构化结果、内容块、工具调用参数和普通消息原样转发。每个字段最多处理 256,000 字符，每个请求处理预算 1,000,000 字符；超出预算的字段原样转发。

请求详情显示可识别字段的原始/转发字符数，每次上游尝试仍单独显示实际返回的 Token；未报告则显示未知。Token 是整次尝试的用量，不能由工具文本字符差推算。正文不存入请求日志。要对照手边的同一份原文，可在本机运行 `python scripts/tool_compression_trial.py --preview 文件名`；不带参数则重跑三组离线实验，全程不发送请求。

组合还有三种可选策略：

- **低估算费用优先**：取同组合、下游、请求协议与流式模式最近最多 20 次有完整计数的成功尝试。至少 3 个样本才用平均输入/输出 Token 数乘以各候选的本地费率，比较同一工作量的 USD 估算。价格未知排在已知之后，明确零价有效。估算不保证下一次请求的账单。
- **已有标准评测高分优先**：仅比较相同上游协议、当前 standard 单轮套件全部完成的本地成绩。分数仅反映那一组有限题目的历史结果。费用和质量策略在无可比数据时轮流首选；有数据后每第 5 次轮流优先尝试，按次请求显示首选依据和样本数。
- **按权重轮询**：每个成员设置 1–100 的权重，默认 1。候选集稳定时，一个完整周期内各成员被首选的次数与权重成正比。

所有策略均可按组合内成员设置共享并发上限（0 不限，最大 256）。流式响应正常结束或关闭时释放名额；满额时跳过该成员，不消耗上游尝试次数。名额按尝试独立登记，worker 异常退出遗留的名额在请求截止时间后 5 秒到期，其他 worker 可再次申请。上述策略沿用现有下游权限、能力筛选与冷却规则。

组合可选「低延迟优先」。策略只比较已授权、能力符合且可转换协议的候选。从上述窗口按组合、下游 Key、请求协议、流式模式及上游成员/协议匹配最近最多 20 次成功尝试；有至少 3 个样本才按尝试总耗时 P50 排序，同分保持配置顺序。旧记录缺少流式标记时不混用。没有足够样本时轮流首选；有样本后每第 5 次轮流优先尝试一个成员，不额外发送探测。请求详情展示排序首选及其样本数、P50 和选择原因；冷却跳过或上游失败仍可能改变最终成员。耗时包含生成时间，受请求长度影响，不代表首 Token 延迟保证。

**部署与恢复：** 同机各 worker 应运行相同版本并使用同一个本地数据库。普通重启后保留组合配置、最近 500 条已提交的结束记录、未过期的会话及冷却；同一成员并发进入冷却时保留最晚到期时间。轮次在 7 天未使用后重新开始。轮次和会话各保留最多 4,096 项，满时优先清理过期项，再淘汰最早到期项。运行状态不随可移植组合配置导出。中断时未完成的请求不会重放，也不会补造成功记录。活动请求视图仍按当前 worker 展示。

活动和历史记录的 `client_source` 由入口设置（`public_api` 下游 API、`web_chat` 内置聊天）；旧记录显示未知。下游 API 仅按 User-Agent 的已知产品前缀记录工具类别 `client_tool`，未识别则为空。类别仅供诊断，不作为身份或授权依据；不保存原始 User-Agent、版本或会话头。失败的 `error_class` 区分请求级原因（如无可用路由、耗尽候选）和每次尝试的原因（如上游限流、上下文超限、串流报错）。管理页按当前语言解释这些代码，结合 HTTP 状态及请求 ID 排障。

展开「组合与供应商指标」（`GET /api/gateway/metrics`）可查看该窗口的样本数、成功率、回退比例以及耗时 P50/P95。组合按稳定 ID 统计，每个结束请求只算一次；两个及以上实际上游尝试算发生回退。供应商按尝试统计，回退比例是该供应商作为第二次及以后尝试的占比。冷却或上下文不匹配而跳过的成员不计尝试；取消、失败和超时计入分母但不算成功。百分位取最近秩（nearest rank），仅使用有耗时的样本。直连和缺少组合 ID 的旧记录单列请求数，其可识别的供应商尝试仍计入供应商指标。

请求历史上方的「当前进程的活动请求」在打开页面或点击该区的刷新时取样。管理接口 `GET /api/gateway/requests/active` 返回进行中总数和最近开始的最多 100 条：包括请求 ID、请求模型、当前上游成员与协议、尝试序号、本次及总耗时。回退时沿用同一请求 ID；流式响应在结束或关闭前保持可见。快照仅来自处理该查询的服务进程，重启后清空，多 worker 部署不跨进程汇总。

展开请求可查看每次上游尝试的 `attempts[].usage`，包括失败后回退的成员。按原生协议取输入、输出、总量，以及上游明确报告的缓存读取、缓存写入或推理 Token。流式只取各字段最近一次报告值，跨协议转换前取样；缺字段表示未知，明确的零保留。跳过的成员和旧记录没有该字段。各协议对缓存、推理是否已包含在输入/输出中的定义不同，不应把这些明细简单相加；请求级 `usage` 和费用仍沿用最终成员的统计口径。

首次内容耗时由网关收到包含文本、工具调用或推理内容的 SSE 数据计算，包含此前失败成员的等待，不等于供应商内部 TTFT。

每次实际尝试的 `cost` 使用该成员报告的输入、输出 Token 和本地模型价格表估算 USD，并随记录保存费率。失败或中断也可以有估算，此时只反映已收到的计数。两种 Token 数不全、无匹配价格或费率无效时，金额为 `null` 并注明原因。已知零费率可以产生零估算。请求底部的「最终成员估算」不汇总此前的回退尝试。这些金额不代表上游账单，也不推算缓存折扣、缓存写入或额外推理费。正文、请求头、凭证明文、原始错误响应均不写入此日志。

组合和运行状态分别保存在现有 SQLite app_state 的 gateway_groups / gateway_cooldowns / gateway_traces 中。完整备份的 `data.gateway` 只包含下游 Key 的非秘密配置、路由允许列表和组合配置，不包含下游 API 密钥、冷却或请求正文/记录；上游供应商与 Key 仍按现有备份规则保存。导入会按供应商 URL/名称和 Key 实际密钥映射本机 ID，重新生成缺失的下游 API 密钥，并只恢复本机能解析的路由。缺失的供应商、Key、模型或路由会保留组合但显示不可用，实际请求 fail-closed；导入不会因为当前健康模型增多而扩大路由权限。replace 会清空旧下游配置和旧组合，merge 按下游 Key 名称合并；冷却和请求记录属于运行状态，不由配置导入覆盖。下游 Key 或上游引用后来删除/停用时，页面显示失效原因，恢复后可重新建立路由。

管理 API：GET `/api/gateway`、POST `/api/gateway/groups`、PUT/DELETE `/api/gateway/groups/<id>`、GET `/api/gateway/requests?q=&status=&page=`、GET `/api/gateway/requests/<id>`。组合保存请求可选 `client_model`，格式为 1–200 个字母、数字、`.`、`_`、`:`、`/` 或 `-`，且不能与同一下游 Key 的管理名称、客户端模型 ID 或真实路由模型冲突。

## 验证

`tests/test_gateway.py` 在隔离存储与模拟网络中验证回退、权限范围、禁用/归档、错误分类、冷却过期、协议选择、并发轮询、会话隔离、流中断/取消/空响应、时间预算与尝试上限、管理认证/只读控制。另通过真实 localhost HTTP 上游和 Chrome 验证组合编辑、模型 ID 替换、429 → 备用成员、增量 SSE、持久化记录与手机布局。未调用真实供应商生成接口。

2026-11-18 工具同步验证：`tests/test_gateway_sync.py` 当前 83 项隔离测试覆盖十二种工具/三十一种协议配置组合、通过公共入口调用模拟上游时的模型 ID 与下游凭证、幂等同步、组合成员变更、凭证轮换、权限撤销、强制/作用域保护、未安装/禁用不写、备份、手工字段保护、部分写入与轮换失败恢复、配置解析和认证/只读；还覆盖 Kimi 窗口与多组合、Continue/Hermes/Grok 配置和恢复、Copilot CLI 三种协议用户条目保留，以及 WorkBuddy CLI 的真实模型 ID、Chat/Responses URL 和 `availableModels` 恢复。新增组合级 `client_model` 的路由、聊天、公共模型目录、工具计划、恢复和非法导入 fail-closed 回归。`tests/check_gateway_sync_browser.py` 已用隔离 HOME、loopback HTTP 和 Chrome 完成九工具验收（OpenCode、Aider、Qwen Code、Kimi Code、Continue、Hermes、Grok Build、Copilot CLI、WorkBuddy Code CLI），覆盖选择、脱敏预览、备份、偏好持久化、direct 恢复、390px 布局和无页面错误，报告 `real_provider_calls: 0`。这里只验证配置文件、本地网关和浏览器流程，不代表真实工具生成或真实供应商已验证。

ZCode：先用对应版本初始化 `~/.zcode/v2/provider_config.json`，退出客户端后再同步。支持 `schemaVersion: 1`；若使用自定义数据目录，请让两个进程使用同一绝对路径的 `ZCODE_PERSONAL_PROVIDER_CONFIG_FILE`。依据 [ZCode 官方配置示例](https://github.com/zai-org/ZCode/blob/main/apps/zcode-cli/docs/usage/03-config.md)，将所选协议写入 `api.type`，下游 Key 写入专用 provider 的 `access.apiKey`。切回直连时移除该条目并恢复仍由网关管理的默认选择；其他 provider 保留顺序。文件和备份权限为 `0600`。旧 `config.json` 不作为此格式读取或迁移。

2026-11-21：加入 Antigravity CLI 专用启动后，16 种工具有隔离配置验收。TraeWork 桌面端尚缺配置与恢复契约；隔离验收不代替真实客户端生成。GW-08 保留进行中。

2026-11-24：复核 [TraeWork 自定义模型](https://docs.trae.cn/work_models) 与 [官方桌面迁移说明](https://docs.trae.cn/work_traework-to-traecode-data-migration)。前者规定界面字段且保存时发起接口请求；后者说明向一体化 TRAE 的应用内迁移，没有定义第三方可用的可逆配置写入格式，不能用于自动同步。

2026-12-15：已迁移到一体化 TRAE 的用户也可在 IDE 或 Agent 窗口中打开「设置 → 模型」。按[一体化 TRAE 自定义模型文档](https://docs.trae.cn/ide_custom-models)，个人自定义模型沿用上述两种协议及完整 URL 选项；提交后会验证连接。若只需暂时停用，在模型列表禁用即可保留配置。文档中的编辑操作只明确支持高级配置，未提供外部读写或恢复格式；手填时建议单独新增一个模型，保留原条目。

设计参考 [9router 的组合与冷却实现](https://github.com/decolua/9router/tree/1855aa44473e88feac9d3f131b9c0c5fc9706b68/open-sse/services)，代码按本项目 Python/Flask 与下游权限结构实现。
## 向量、搜索与预录音频（EXT-01）

在供应商中选择下表中的协议，设置 API 根地址与 Key，手动录入模型 ID。下游 Key 单独勾选对应权限并选择模型。三个接口都接受下游 Bearer 凭证，路径也可加 `/api` 前缀。它们是直连接口：每次选第一个符合权限、库存和协议的成员，只发一次请求。模型名或已有聊天、Audio 权限不会自动开启这些接口。

| 供应商协议 / 下游权限 | 客户端 POST | 上游与返回值 |
| --- | --- | --- |
| `openai_embeddings` / `embedding` | `/v1/embeddings`：`{"model":"text-embedding-3-small","input":["示例"]}` | OpenAI `POST /v1/embeddings`，Bearer；只接受浮点向量，按输入索引返回。最多 32 段文本、合计 64000 字符，可指定 1–4096 维；模型自身限制仍适用。记录上报的输入及总 Token。 |
| `tavily_search` / `search` | `/v1/search`：`{"model":"tavily-basic","query":"示例","max_results":3}` | Tavily `POST /search`，Bearer；`model` 是本地库存标识，不发给 Tavily。固定 `basic`，只返标题、HTTP(S) 地址和摘要；查询最多 1000 字符、1–10 条结果，记录上报的 `search_credits`。 |
| `deepgram_listen` / `transcription` | `/v1/listen?model=nova-3`：`Content-Type: audio/wav`，正文为 PCM WAV | Deepgram `POST /v1/listen?model=…`，`Authorization: Token …`；限预录、4 MiB、60 秒，取一个转写声道的首选文本为 `text`，记录上报的 `audio_seconds`。 |

示例根地址分别为 `https://api.openai.com/v1`、`https://api.tavily.com`、`https://api.deepgram.com`。这些协议不执行自动健康探测。请求数日限额生效；目前没有可靠的发送前费用上界，启用美元预算的下游 Key 会在发送前收到 `422 budget_cost_unknown`。用量缺失时留空，不按零费用处理。请求详情可按 `X-Request-ID` 对照；不保存查询、向量、录音、转写文本或上游原始错误。

兼容范围为上述三种 HTTP 契约；验证使用隔离存储和本地回环 HTTP，未验证真实账号、费用或模型可用性。搜索不支持爬取、研究或高级检索，转写不支持 WebSocket、远程音频 URL 或说话人分离。
