# 后端引擎差异说明 / Backend Engine Differences

本文说明 AI Switch 各后端引擎适配器的配置路径、同步行为与能力差异。  
English summary tables follow the Chinese sections.

相关：[快速入门](./quickstart.md) · [Codex 排障](./troubleshoot-codex.md) · [适配器贡献](./adapter-contribution.md)

---

## 总览

| 引擎 | 适配器 | BYOK | 多供应商并存 | 自定义 Base URL | 配置格式 | 活跃供应商切换 |
|------|--------|------|--------------|-----------------|----------|----------------|
| OpenClaw | `openclaw` | ✅ | ✅ | ✅ | JSON | 网关内模型选择 |
| OpenCode | `opencode` | ✅ | ✅ | ✅ | JSONC + auth.json | 工具内选择 |
| Claude Code | `claude-code` | ✅ | ❌ 单 Key | ✅ `ANTHROPIC_BASE_URL` | JSON env | 最后写入覆盖 |
| **Codex CLI** | `codex-cli` | ✅ | ✅ `model_providers` | ✅ | TOML + auth.json | **一键切换** |
| Cline | `cline` | ✅ | 有限 (openai/anthropic) | ✅ | JSON | 最后写入覆盖 |
| Aider | `aider` | ✅ | ✅ 多 `api-key` | 部分 | YAML | 工具内选择 |
| Continue.dev | `continue` | ✅ | ✅ models 列表 | ✅ | JSON/YAML | 工具内选择 |
| Hermes Agent | `hermes` | ✅ | ✅ 多环境变量 | 部分 | YAML + .env | 环境变量 |
| QwenCode | `qwencode` | ✅ | ✅ modelProviders | ✅ | JSON + .env | 工具内选择 |
| Kimi Code | `kimi-code` | ✅ | ✅ providers 表 | ✅ | TOML | default_model |
| Goose | `goose` | ✅ | ✅ 多 env | 部分 | YAML secrets | 环境变量 |
| Grok CLI / Grok Build | `grok-cli` | ✅ | direct 多 Key / gateway 单组合 | ✅ | `.env` 或 `$GROK_HOME/config.toml` | `GROKCLI_PROVIDER` 或 `models.default` |
| Copilot CLI | `copilot-cli` | ✅ 有限 | ❌ 单 BYOK | ✅ | JSON byok | 覆盖 |
| WorkBuddy Code CLI | `workbuddy` | ✅ | ✅ `models[]` | ✅ | JSON `models.json` | `availableModels` |
| Pi CLI | `pi-cli` | ✅ | ✅ 每供应商/Key 独立 provider | ✅ | `~/.pi/agent/models.json` | Pi `/model` |
| Factory Droid | `factory-droid` | ✅ | ✅ 多 custom models | ✅ | `~/.factory/settings.json` | Droid `/model` |
| Kilo CLI | `kilo` | ✅ | ✅ 多自定义 Provider | ✅ | `~/.config/kilo/kilo.json` | Kilo `/model` |
| Charm Crush | `crush` | ✅ | ✅ 多 Provider | ✅ | `$XDG_CONFIG_HOME/crush/crush.json` | Crush `/model` |
| Oh My Pi | `oh-my-pi` | ✅ | ✅ 多 provider/model | ✅ | `~/.omp/agent/models.yml` | OMP `/model` |
| Devin CLI | `devin` | ✅ 专用 | 仅 Devin 系 | — | JSON + credentials.toml | 专用 token |
| Antigravity | `antigravity` | ✅ | 仅 Google | ✅（环境变量） | JSON + 环境变量 | 覆盖 |
| Cursor CLI | `cursor-cli` | ❌ 只读 | — | — | JSON | 账号体系 |
| **TRAE Work** | `trae-work` | ✅（仅 UI/项目托管清单） | ✅（项目托管清单） | ✅（UI 字段） | UI + 项目托管 JSON | TRAE Settings > Models |
| Cherry Studio | `cherry-studio` | 手动导入 | 用户逐协议导入 | ✅ | 官方 provider deep link | 客户端确认 |
| Cindy | `cindy` | 手动导入 | 用户确认的多协议连接 | ✅ | 官方 provider deep link / JSON 文件 | 客户端确认 |

Cherry Studio 与 Cindy 不会由 Sync 自动写配置。后端详情中的“导入供应商”按客户端官方导入格式生成含明文 Key 的私密链接/文件；用户还需在客户端核对并确认。适配范围、端点限制和测试边界见[桌面客户端导入说明](./desktop-client-imports.md)。

### 安装形态：CLI / 客户端 / 插件

后端产品可能以多种形式安装，检测统一走 `detect_install()`（`backends/base.py`）：

| 形态 | `install_kinds` | 判定依据 | 典型引擎 |
|------|-----------------|----------|----------|
| **CLI** | `cli` | PATH 上可执行文件（`cli_available`） | OpenCode、Aider、Goose、Hermes、OpenClaw |
| **桌面客户端** | `app` | 安装目录 / `.app` / `Program Files` / 进程 | Cursor、TRAE Work、OpenClaw gateway |
| **IDE 插件** | `extension` | VS Code / Cursor 扩展目录 | Cline、Continue、Codex（ChatGPT 扩展） |
| **配置痕迹** | `config` | 仅配置文件存在（弱证据，按需开启） | 部分 CLI 仅有 `~/.tool` 配置 |

状态字段：

- `installed` / `running` / `version` / `message`
- `install_kinds`: 如 `["cli","extension"]`
- UI 徽章会附加形态标签，例如 `运行中 · CLI+Ext`

规则：

1. **任一形态命中即视为已安装**（可同步）
2. **未安装一律不同步**
3. 插件形态的「运行中」≈ 宿主 IDE 进程在跑
4. CLI 形态的「运行中」≈ CLI/守护进程在跑（如 OpenClaw gateway、Codex app-server）
5. 管理器自己写入的配置目录 **不能单独** 作为插件已安装证据（Cline / Continue）

### 跨平台路径约定（macOS / Windows / Linux）

通用助手在 `backends/base.py`：

| 助手 | macOS / Linux | Windows |
|------|---------------|---------|
| `home_dot_dir("x")` | `~/.x` | `%USERPROFILE%\.x` |
| `home_config_dir("x")` | `~/.config/x` 或 `$XDG_CONFIG_HOME/x` | `%APPDATA%\x` |
| `home_data_dir("x")` | `~/.local/share/x` 或 `$XDG_DATA_HOME/x` | `%LOCALAPPDATA%\x` |
| `process_running` | `ps` | `tasklist` / PowerShell |
| `vscode_extension_roots` | `~/.vscode/extensions` 等 | `%USERPROFILE%\.vscode\extensions`、`%APPDATA%\Code\User\extensions` 等 |

主要引擎配置根目录：

| 引擎 | macOS/Linux | Windows |
|------|-------------|---------|
| OpenClaw | `~/.openclaw` | `%USERPROFILE%\.openclaw` |
| OpenCode auth | `~/.local/share/opencode` | `%LOCALAPPDATA%\opencode` |
| OpenCode config | `~/.config/opencode` | `%APPDATA%\opencode` |
| Codex | `~/.codex`（或 `$CODEX_HOME`） | `%USERPROFILE%\.codex` |
| Claude Code | `~/.claude` | `%USERPROFILE%\.claude` |
| Goose | `~/.config/goose` | `%APPDATA%\goose` |
| Devin | `~/.config/devin` + data dir | `%APPDATA%\devin` / `%LOCALAPPDATA%\devin` |
| TRAE Work | 见上文 TRAE 节 | 见上文 TRAE 节 |

---

## 各引擎详解

### 供应商端点如何影响同步

在供应商设置选 **OpenAI Chat** 或 **OpenAI Responses**，会将文本模型限定在对应协议。模型手动选择或有效探测与该协议冲突时，该模型不写入；强制同步也不转换协议。选通用 **OpenAI** 则保留按模型、按工具自动选择。修改后重新推送，工具重新加载配置即可。

| 直连适配器 | 显式 OpenAI 端点 |
| --- | --- |
| OpenClaw、OpenCode、Qwen Code、Kimi Code、WorkBuddy Code CLI | Chat 或 Responses，写入对应的原生配置 |
| Codex CLI | 只同步 Responses |
| Aider、Cline、Continue、Goose、Hermes、旧版 Grok CLI、Copilot CLI 的旧版 BYOK、TRAE Work、ZCode | 当前直连写入路径仅接受 Chat 类 OpenAI 端点，Responses 跳过；工具自身的供应商限制仍适用 |
| Pi CLI、Factory Droid | Chat、Responses、Anthropic Messages；分别使用 Pi `openai-completions` / `openai-responses` / `anthropic-messages` 与 Droid `generic-chat-completion-api` / `openai` / `anthropic` |
| Kilo CLI、Charm Crush | Chat、Responses、Anthropic Messages；按其官方自定义 Provider SDK/type 配置分别拆分协议 Provider |
| Oh My Pi | Chat、Responses、Anthropic Messages；按官方 `models.yml` provider/model `api` 分别写入协议定义 |
| Claude Code、Antigravity、Cursor CLI、Devin | 原生协议或登录凭证路径，不接收显式 OpenAI 端点 |

这里描述的是本项目的**直连适配器**。通过网关连接时，配置跟随所选组合的协议；例如 Hermes、官方 Grok Build 和 Copilot CLI 的网关配置支持 Responses，详见[网关工具矩阵](smart-gateway.md)。

### OpenClaw (`backends/openclaw.py`)

- **目录**: `~/.openclaw/`
- **文件**: `openclaw.json`、`agents/main/agent/auth-profiles.json`、`models.json`
- **差异**:
  - 最完整的多供应商/多模型同步，写入 OpenClaw 网关认可的 provider 结构
  - 会过滤网关不兼容模型（如部分 xAI multi-agent）
  - 支持从 OpenClaw 反向导入用量与配置
  - 版本有最低/推荐要求（≥ 2026.3.0 / 推荐 2026.6.11+）

### OpenCode (`backends/opencode.py`)

- **Auth**: `~/.local/share/opencode/auth.json` → `{ providerId: { type: "api", key } }`
- **Config**: `~/.config/opencode/opencode.jsonc`（及 `.json` 镜像）
- **差异**:
  - 内置供应商（models.dev）仅需 auth；自定义/代理需写 `provider.<id>`（npm、baseURL、models）
  - 自定义 endpoint 会按 `endpoint_type` 选择 `@ai-sdk/openai-compatible` / anthropic / google
  - 用 `_managed: ai-switch` 标记托管项，便于 reconcile 清理

### Claude Code (`backends/claude-code.py`)

- **文件**: `~/.claude/settings.json`（`env.ANTHROPIC_API_KEY` / `ANTHROPIC_BASE_URL`）
- **差异**:
  - **仅 Anthropic 兼容**供应商会同步
  - 单活跃 Key：后写入覆盖
  - 另暴露 `~/.claude.json`、keybindings 供编辑（不同步 Key）

### Codex CLI (`backends/codex-cli.py`)

- **目录**: `$CODEX_HOME` 或 `~/.codex/`
- **文件**: `auth.json`（`OPENAI_API_KEY`）、`config.toml`（`model_provider`、`model`、`[model_providers.*]`）
- **差异**（相对其他引擎最关键）:
  - 官方支持多 `model_providers` 与 `model_provider` 指针
  - 自定义供应商 **不能** 占用保留 ID：`openai` / `ollama` / `lmstudio`
  - 简单改官方 OpenAI 地址可用顶层 `openai_base_url`，不必新建 provider
  - AI Switch 会：
    1. 将健康 Key 同步为 `[model_providers.aiswitch-<id>]`（base_url、wire_api、name）
    2. 把当前活跃 Key 写入 `auth.json` 的 `OPENAI_API_KEY`
    3. 提供 **一键切换活跃供应商**（改 `model_provider` + auth + 可选 `model`）
  - `wire_api`：默认 `chat`；官方 OpenAI / 显式 responses 端点用 `responses`
  - 配置优先级：CLI 标志 > 项目 `.codex/` > profile 文件 > 用户 `config.toml`

### Cline (`backends/cline.py`)

- **路径**: `~/.cline/data/secrets.json`、`~/.cline/config.json`
- **差异**: 基本二分 OpenAI / Anthropic；baseUrl 写在 `apiProvider`

### Aider (`backends/aider.py`)

- **路径**: `~/.aider.conf.yml`（及 model settings/metadata）
- **差异**: `api-key` 列表 `provider=secret`；映射 openai/anthropic/deepseek/gemini/openrouter

### Continue.dev (`backends/continue.py`)

- **路径**: `~/.continue/config.json`（或 yaml）
- **差异**: `models[]` 每项 title/provider/apiKey/apiBase；可多模型并存

### Hermes Agent (`backends/hermes.py`)

- **路径**: `~/.hermes/config.yaml`、`~/.hermes/.env`
- **差异**: 按供应商映射 `OPENAI_API_KEY`、`ANTHROPIC_API_KEY` 等独立 env

### QwenCode (`backends/qwencode.py`)

- **路径**: `~/.qwen/settings.json`、`.env`
- **差异**: DashScope/DeepSeek 专用 env；通用走 `modelProviders.openai[]`

### Kimi Code (`backends/kimi-code.py`)

- **路径**: `$KIMI_CODE_HOME` 或 `~/.kimi-code/config.toml`、`tui.toml`
- **差异**:
  - `providers` / `models` 表，托管 ID 前缀 `aiswitch@`
  - 类型：`kimi` / `openai` / `anthropic` / `google-genai`
  - 可写 `default_model` 与 coding 相关 services

### Goose (`backends/goose.py`)

- **路径**: `~/.config/goose/config.yaml`、`secrets.yaml`
- **差异**: 已知供应商 → 标准 env 名；支持 `custom_providers` 目录展示

### Grok CLI (`backends/grok-cli.py`)

- **direct 路径**: `~/.grok-cli/.env`，保持旧 `@stevederico/grok-cli` 的多 Key env + `GROKCLI_PROVIDER`；未知供应商走 `CUSTOM_API_KEY` / `CUSTOM_BASE_URL`
- **gateway 路径**: 官方 Grok Build 的 `$GROK_HOME/config.toml`（默认 `~/.grok/config.toml`），写入一个 `model.<id>` BYOK 条目与 `models.default`
- **协议**: `chat_completions`、`responses`、`messages`；官方字段为 `model`、`base_url`、`api_key`、`api_backend`
- **依据**: [Grok Build Settings](https://docs.x.ai/build/settings)；网关路径与 legacy `.env` 路径隔离，切回 direct 仅恢复字段日志仍拥有的官方 TOML 字段

### Copilot CLI (`backends/copilot-cli.py`)

- **direct 路径**: 既有适配器保留 `~/.copilot/settings.json` 的 legacy `byok` 段
- **gateway 路径**: 官方 `~/.copilot/providers.json`（`COPILOT_HOME` / `COPILOT_PROVIDERS_CONFIG` 可覆盖）和 `settings.json` 的 `model`
- **协议**: OpenAI Chat Completions、OpenAI Responses（`wireApi: responses`）和 Anthropic Messages
- **差异**: 单组合；保留官方 provider/model 列表中的用户条目，gateway 项使用 `aiswitch-gateway-` 前缀，切回 direct 恢复本功能管理项
- **依据**: [Copilot CLI BYOK](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-llm-models) 与[配置目录](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-config-dir-reference)

### Pi CLI (`backends/pi_cli.py`)

- **文件**：`~/.pi/agent/models.json`（`PI_CODING_AGENT_DIR` 可指定 agent 目录）
- **协议**：Pi 原生 `openai-completions`、`openai-responses`、`anthropic-messages`；模型可分别指定 api/baseUrl
- **合并**：每个供应商+Key 使用独立 `ai-switch-<id>` provider；同步仅替换该 ID，保留其它 provider 和根设置。凭证按 Pi 语法转义为字面值；保留 secret 类型，不把它当作环境变量/命令。
- **限制**：Microsoft Azure `api-key` 样式的 OpenAI Chat 不写入（Pi 通用 OpenAI 兼容 auth 使用 Bearer）；其它非 HTTP(S) 或带 query/fragment 的自定义 URL 跳过。
- **安全**：安装检测只查 `pi` CLI；缺 CLI、禁用、坏 Key 或网关模式不写入。无损处理以目标文件的并发/手改保护为前提；非法/重复键 JSON 或符号链接 fail-closed。
- **依据**：[配置路径](https://docs.pi.dev/latest/configuration)、[models.json 契约](https://docs.pi.dev/latest/models-configuration)、[兼容端点](https://docs.pi.dev/latest/models)

### Factory Droid (`backends/factory_droid.py`)

- **文件**：`~/.factory/settings.json` 的 `customModels`；仅通过实际检测到的 `droid` CLI 同步。
- **协议**：Chat→`generic-chat-completion-api`，Responses→`openai`，Messages→`anthropic`；使用官方 camelCase Base URL / provider / model 字段。
- **合并**：管理项以 displayName 前缀标签标记，只替换/删除本工具的模型，保留用户模型、其它设置及数组顺序；坏 JSON 或非法 `customModels` 不写入。
- **限制**：含 `${...}` 的 Key 不写入（Droid 会把它解释为环境变量引用）；key 值始终是本地直连凭证，不进入 AI Switch 审计/日志。
- **依据**：[Factory BYOK 文档](https://docs.factory.ai/model-independence/byok)。组织策略可能禁止 BYOK；同步配置本身不代表 Droid 已成功运行该模型。

### Kilo CLI (`backends/kilo.py`)

- **文件**：`~/.config/kilo/kilo.json`（XDG 配置根目录）
- **配置**：Kilo `provider` 表；Chat / Responses / Messages 分别选择 `@ai-sdk/openai-compatible`、`@ai-sdk/openai`、`@ai-sdk/anthropic`。
- **边界**：AI Switch 管理的 Provider ID 以 `ai-switch-` 开头；不覆盖同名用户 Provider，合并写入并仅清理自有前缀项。协议模板不猜测额外请求头。

### Charm Crush (`backends/crush.py`)

- **文件**：`$XDG_CONFIG_HOME/crush/crush.json`，未设置时为 `~/.config/crush/crush.json`。
- **配置**：Crush `providers` 表。按协议拆成 `completions`、`responses`、`messages` Provider，避免单个 Crush Provider 混用 Base URL 或 wire format。
- **边界**：保留 Crush 其他配置项，仅维护 `ai-switch-` Provider；新版官方更推荐 Bash `crushrc`，本适配器使用仍受支持的 JSON 格式并不改写脚本。

### Oh My Pi (`backends/oh_my_pi.py`)

- **文件**：`$PI_CODING_AGENT_DIR/models.yml`（如配置）或 `~/.omp/agent/models.yml`；已有 `models.yaml` 时沿用现有文件。
- **配置**：官方 `providers` 映射；协议按 `openai-completions`、`openai-responses`、`anthropic-messages` 显式写在模型上，Base URL 和 Bearer 认证位于各自隔离的 provider。
- **保真**：通过 `ruamel.yaml` round-trip 模式保留手工 YAML 注释/字段；并使用原子替换和 symlink/并发变更保护。拒绝 `!` 开头密钥，避免被 OMP 解释为 shell 命令；字面 `$` 不会被写成命令或环境变量引用。

### Devin CLI (`backends/devin.py`)

- **路径**: `~/.config/devin/config.json`、credentials.toml
- **差异**: 仅 Devin/Windsurf 等专用 token，非通用 OpenAI 同步

### WorkBuddy Code CLI (`backends/workbuddy.py`)

- **路径**: 用户级 `~/.codebuddy/models.json`；项目级 `.codebuddy/models.json` 具有更高优先级，但本适配器只写用户级文件，避免把网关凭证写入项目目录
- **官方字段**: `models[].id`、`name`、`vendor`、`apiKey`、`url`、`api`；Chat Completions 要求完整 `/chat/completions` URL，Responses 使用基础 URL并设置 `api: openai-responses`
- **网关差异**: 一个组合，保留用户模型；AI Switch 使用真实上游模型 ID 和 `vendor: AI Switch Gateway` 标记托管条目，`availableModels` 同步默认模型列表；切回 direct 按字段 journal 恢复仍由本功能拥有的内容
- **范围**: 只支持官方 Code CLI 的 OpenAI interface。WorkBuddy 桌面端有独立的模型设置路径和产品格式，本适配器不宣称两者兼容，也不写桌面端配置
- **依据**: [CLI models.json](https://www.workbuddy.ai/docs/cli/models)、[CLI settings](https://www.workbuddy.ai/docs/cli/settings)、[CLI directory](https://www.workbuddy.ai/docs/cli/codebuddy-dir)；尚未启动真实 WorkBuddy CLI 生成

### Antigravity (`backends/antigravity.py`)

- **路径**: `~/.gemini/antigravity-cli/settings.json`
- **官方 CLI 语义**: `modelProvider: "gemini"` 使 CLI 从进程环境读取 `GEMINI_API_KEY`；可选的 `GOOGLE_GEMINI_BASE_URL` 也来自进程环境。`customModelsConfig.customModels[]` 可在该模式下增加 Gemini API 模型，`modelName` 形如 `gemini-api://<base_url>/models/<model>`。
- **当前适配器边界**: 旧 direct 适配器仍以 `settings.json` 为同步目标，但官方文档没有定义把 API Key 或 endpoint 环境变量持久化到该 JSON 的方式；因此不能把其 JSON 写入行为当作官方环境配置，也没有接入 AI Switch 网关同步。官方明确 `.env` 不生效，后续若要修正 direct 同步，需要先定义可逆的启动环境管理策略。
- **来源**: [CLI settings](https://antigravity.google/docs/settings/)、[CLI reference](https://antigravity.google/docs/cli/reference/)、[Authenticate](https://antigravity.google/docs/install/)

### Cursor CLI (`backends/cursor-cli.py`)

- **BYOK**: 否（账号体系）
- **差异**: 只读展示配置；不同步系统 Key

### TRAE Work (`backends/trae_work.py`)

- **产品**: [TRAE Work](https://www.trae.ai/) / TRAE IDE（Settings > Models 自定义模型）
- **文档**: https://docs.trae.ai/ide/models
- **配置 / 数据目录（跨平台）**:
  - **macOS**: `~/Library/Application Support/Trae*`、`Trae Work*`
  - **Windows**: `%APPDATA%\Trae*`、`%LOCALAPPDATA%\Trae*`（及 `ByteDance\Trae*`）；安装包常见于 `%LOCALAPPDATA%\Programs\Trae\`、`%ProgramFiles%\Trae\`
  - **Linux**: `~/.config/Trae*`、`~/.local/share/Trae*`
- **项目托管清单（不是 TRAE 官方格式）**:
    - macOS/Linux: `~/.trae-work/ai-switch-models.json`
    - Windows: `%APPDATA%\ai-switch\trae-work\ai-switch-models.json` 与 `~/.trae-work/ai-switch-models.json`
    - 若检测到产品目录，同时写入 `ai-switch-models.json` 与 `User/globalStorage/ai-switch.trae-work/models.json`
- **差异**:
  - TRAE 官方以 **UI 添加自定义模型** 为主（API 格式：OpenAI Chat Completions 或 Anthropic Messages；请求 URL + model ID + 认证信息）
  - 适配器将健康 Key 写成 **AI Switch 自定义 JSON 清单**，便于对照导入；字段：`apiFormat` / `baseUrl` / `modelId` / `apiKey`。官方没有确认该文件、`User/globalStorage` 路径或这些字段是 TRAE 的持久化 schema，TRAE 不会因该清单存在而自动加载模型。
  - 因此 TRAE 当前保留 direct 适配器的项目托管行为，但没有接入智能网关同步；不会把该清单描述为官方配置，也不会据此推断字段级恢复契约。
  - 安装检测：可执行文件 / 应用数据目录 / 进程（Windows 用 `tasklist`/`Get-CimInstance`）；**未安装不同步**
  - 运行中：跨平台进程名匹配（`Trae.exe` / `Trae.app` / `Trae Work` 等）
  - 若官方后续公开可维护的落盘格式、凭证归属和恢复规则，再评估替换项目托管清单并接入网关同步

---

## 同步策略共性（`BackendAdapter`）

1. `should_sync(vendor, key)`：后端未禁用、Key 启用、健康可同步、且在 `sync_vendors` 白名单（或 `all`）
2. 生命周期：`on_key_added` / `on_key_updated` / `on_key_removed` / `reconcile` / `sync_from_backend`
3. 每后端可在 UI「同步」页关闭同步或限制供应商

---

## Codex 一键切换供应商

在 **后端引擎 → Codex CLI** 详情中：

1. 同步会把各供应商写入 `~/.codex/config.toml` 的 `[model_providers.aiswitch-…]`
2. 点击 **切换为活跃** 会：
   - 设置 `model_provider = "<id>"`
   - 更新 `auth.json` 的 `OPENAI_API_KEY`
   - 若有默认模型则写入 `model`
3. 之后在终端运行 `codex` 即使用该供应商

### API 端点

#### 获取供应商列表

```http
GET /api/backends/codex-cli/providers
```

响应示例：
```json
{
  "providers": [
    {
      "id": "aiswitch-1",
      "name": "OpenAI",
      "base_url": "https://api.openai.com/v1",
      "env_key": "OPENAI_API_KEY",
      "wire_api": "responses",
      "vendor_id": "1",
      "vendor_name": "OpenAI",
      "active": true,
      "managed": true
    },
    {
      "id": "aiswitch-2",
      "name": "DeepSeek",
      "base_url": "https://api.deepseek.com/v1",
      "env_key": "DEEPSEEK_API_KEY",
      "wire_api": "chat",
      "vendor_id": "2",
      "vendor_name": "DeepSeek",
      "active": false,
      "managed": true
    }
  ],
  "active_provider": "aiswitch-1"
}
```

#### 切换供应商

```http
POST /api/backends/codex-cli/switch-provider
Content-Type: application/json
```

请求体（方式一：直接指定 provider_id）：
```json
{ "provider_id": "aiswitch-2" }
```

请求体（方式二：通过 vendor_id）：
```json
{ "vendor_id": "2", "key_id": "optional" }
```

响应示例：
```json
{
  "success": true,
  "active_provider": "aiswitch-2",
  "message": "Switched to aiswitch-2"
}
```

### 配置文件结构

`~/.codex/config.toml` 示例：
```toml
model_provider = "aiswitch-1"

[model_providers.aiswitch-1]
name = "OpenAI"
base_url = "https://api.openai.com/v1"
env_key = "OPENAI_API_KEY"
wire_api = "responses"

[model_providers.aiswitch-2]
name = "DeepSeek"
base_url = "https://api.deepseek.com/v1"
env_key = "DEEPSEEK_API_KEY"
wire_api = "chat"
```

---

## 添加新后端

1. 在 `backends/` 新增继承 `BackendAdapter` 的 Python 文件  
2. 实现 `name`、`display_name`、生命周期与 `config_files`  
3. 包自动发现注册，无需改 `__init__.py`  
4. 在本文件补充差异说明  

---

## English quick reference

| Concern | Multi-provider engines | Single-slot engines |
|---------|------------------------|---------------------|
| Store many keys | OpenClaw, OpenCode, Aider, Continue, Hermes, Kimi, Goose | Claude Code, Codex active auth, Cline pair, Copilot BYOK |
| Custom base URL | Most BYOK adapters | Cursor (N/A) |
| Active switch UI | **Codex CLI** (first-class) | Grok CLI via env `GROKCLI_PROVIDER` |
| Config style | JSON / JSONC / YAML / TOML / .env | — |

See also: [OpenAI Codex config basics](https://developers.openai.com/codex/config-file/config-basic), [Advanced config / model providers](https://developers.openai.com/codex/config-file/config-advanced).
