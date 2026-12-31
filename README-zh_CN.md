<p align="center"><a href="README-zh_CN.md">简体中文</a> · <a href="README-zh_TW.md">繁體中文</a> · <a href="README.md">English</a></p>

# AI Switch

[![CI (main)](https://github.com/kingkate2009-droid/ai-switch/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/kingkate2009-droid/ai-switch/actions/workflows/ci.yml)

**本地 AI 控制台：统一管理 Key、连接编程工具、路由模型请求。**

集中管理供应商和多把 API Key，检测可用性，预览配置后同步到兼容的已安装工具；也可通过本网关的模型组合统一接入。在内置对话里测试模型，查看可观测会话/后台任务，区分供应商实报费用与本地估算。

本地优先，不是托管密钥服务。健康检测、生成、额度查询、通知及浏览器签到仍可能访问外部服务并消耗额度。

[下载发行版](https://github.com/kingkate2009-droid/ai-switch/releases) · [完整功能说明（English）](README.md) · [v2.6.0 更新说明](docs/release-notes-2.6.0.md)

## v2.6.0 重点更新

- **Cherry Studio / Cindy**：官方格式供应商导入链接，Cindy 支持完整 JSON 文件；用户显式确认导出，再到客户端确认。不写客户端私有数据库，不参加自动同步。
- **智能下游网关**：授权范围内模型组合、独立客户端模型 ID、优先级/轮询/会话保持、输出前回退、协议转换、冷却、预算及脱敏请求记录。
- **对话与媒体**：搜索选择供应商/Key/模型、流式回复、文件/图片附件、本地文档提取、工具卡片、HTML/SVG 隔离预览、历史导出恢复及原视频任务找回。
- **监控中心**：后端引擎清单、网页对话生命周期、OpenCode/Codex 原生会话采集、外部 Agent 心跳与协作命令。其他引擎没有采集器时明确显示，不虚构会话。
- **统计与价格**：Codex 用量增量导入、去重、逐模型费率编辑；区分实报/估算/历史来源未知，缓存 Token 未计价时明确展示。
- **浏览器签到**：Chrome 扩展复用当前登录 profile、串行批量、点击标记持久化、每日历史/失败原因、北京时间跨日重置、单项五分钟截止。
- **模板与 Skill**：来源可追溯的提示词/质量题库及 78 个固定提交的原版 Skill 包，保留各自许可证。

## 快速开始

### 下载运行

从 [Releases](https://github.com/kingkate2009-droid/ai-switch/releases) 下载 Windows x64、macOS Apple Silicon 或 Linux x64 压缩包，解压后运行 `ai-switch` / `start.sh` / `start.bat`，打开 **http://127.0.0.1:8787**。

当前自动构建不含 macOS Intel；Intel 用户可从源码运行或本机构建。浏览器签到扩展需单独加载，桌面二进制不内置 Chrome/Poppler/FFmpeg。

### 源码运行（Python 3.11+）

```bash
git clone https://github.com/kingkate2009-droid/ai-switch.git
cd ai-switch
python3 -m venv .venv
source .venv/bin/activate
# Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
python run.py
```

PDF 提取需 Poppler（`pdfinfo`、`pdftotext`），视频检查需 FFmpeg（`ffprobe`）。macOS 可安装 `brew install poppler ffmpeg`；Debian/Ubuntu 安装 `poppler-utils ffmpeg`。

### Docker / npm

```bash
docker compose up -d --build
docker compose logs
# 或使用依赖本机 Python 环境的 GitHub launcher：
npx github:kingkate2009-droid/ai-switch
```

Compose 只发布本机 `127.0.0.1:8787`，容器因监听全部接口会在启动日志打印访问令牌。容器不能自动发现宿主机工具/浏览器；默认 OpenClaw 挂载为只读，不是可写同步目标。GitHub 发版不代表发布到了 npm registry。

### 首次使用

1. 添加供应商和 Key，或批量导入。
2. 选择模型并检测；**真实检测和测试消息可能计费**。
3. 后端引擎确认安装/协议和预览，再推送配置。
4. 在工具或对话页测试；Cherry Studio/Cindy 改用「导入供应商」，客户端需二次确认。

## 保留的关键行为

- 未安装的工具不写入；协议不兼容时跳过，不用强制同步冒充协议转换。
- Key 可关闭健康监控；关闭探测不等于验证了模型能力。
- [定时图片生成任务](docs/scheduled-tasks.md)：名称、供应商/Key/模型、单次/每天/间隔调度、服务端保存目录选择及运行历史。默认停用，启用或立即执行须确认费用。
- 可关闭模型清单自动抓取并录入手工模型 ID；抓取失败保留旧清单，成功返回空清单则清空。
- 模型显示别名不替换真实请求 ID；后端请求头模板可导入供应商，覆盖须明确选择。
- 网关只在客户端输出前按规则回退；跨协议流会有界缓冲后重建，并非原生逐 Token 透传。
- 网页不执行模型工具调用；HTML/SVG 作品运行在受限 sandbox。
- 对话历史在浏览器本地，可手动导出/恢复；停止视频轮询不会撤销已提交的供应商任务。
- 账号登录身份与 API Key 分离；账号池选择/换号是预览能力，不代表自动 OAuth 网关调度已启用。

## 客户端与验证边界

主要工具包括 OpenClaw、OpenCode、Codex CLI、Claude Code、Aider、Cline、Continue、Hermes、Qwen Code、Kimi Code、Goose、Grok CLI/Build、Copilot CLI、WorkBuddy Code CLI、Pi CLI、Oh My Pi、Factory Droid、Kilo、Crush；其他产品专用适配器有单独限制。注册不等于支持全部协议、全部同步模式或原生会话采集。[完整矩阵](docs/backends.md)。

Cherry Studio 按官方 `providers/api-keys` v1 每次导出一个兼容协议，不能保留自定义 Header 的 Key 会被排除；Cindy 按 `provider/import` v1 保留兼容端点、选中模型 ID/别名和自定义 Header，过长提供完整文件。**链接/文件含明文 Key，Base64 不是加密，不可分享。** 本地隔离测试不证明真实客户端导入、OS scheme 唤起或真实供应商调用成功。

签到扩展通过 `chrome://extensions` 开发者模式加载 `browser-extension/`，刷新 AI Switch 后在扩展弹窗批量授权站点。复用当前 Chrome 登录态，不启独立 profile；不绕过 CAPTCHA，不自动管理多组用户名/密码。真实站点行为仍需用户验收。

## 安全与费用

- 默认只监听 `127.0.0.1:8787`；对外监听默认要求管理令牌。管理令牌与下游 Key 不可混用，对外部署需可信网络和 HTTPS。
- 主配置/KV 状态在 `~/.ai-switch/ai-switch.db`，升级前备份整个目录；旧 JSON 可能迁移，不要只备份 `data.json`。
- 本机数据库、客户端配置、备份、对话历史和导入链接都应视为敏感。可选静态加密不保护明文导出或客户端配置中的凭证。
- **已知未修安全项**：旧供应商探测 session 仍关闭 TLS 证书校验（[issue #11](https://github.com/kingkate2009-droid/ai-switch/issues/11)）；本版不宣称修复。部分旧适配器原子写入/坏配置处理问题也仍开放。
- 费用估算不是供应商账单。缓存费率未知时只展示已计价部分及未计价 Token；质量诊断会产生真实请求，不是官方基准排行榜。
- 仅本机检查而不启动健康/图片任务调度：`AI_SWITCH_NO_SCHEDULER=1 AI_SWITCH_NO_TASK_SCHEDULER=1 python run.py`；不改持久监控或任务设置。

## 界面示例

以下为旧版隔离演示、使用虚构数据；不是新版实机验收证据，布局可能变化。

<p align="center"><img src="docs/screenshots/01-dashboard.png" alt="虚构数据仪表盘" width="820"></p>
<p align="center"><img src="docs/screenshots/02-vendors.png" alt="供应商示例" width="390"> <img src="docs/screenshots/03-backends.png" alt="后端示例" width="390"></p>

## 文档与开发

- [快速入门](docs/quickstart.md) · [后端差异](docs/backends.md) · [桌面客户端导入](docs/desktop-client-imports.md)
- [智能网关](docs/smart-gateway.md) · [对话/附件/媒体/历史](docs/chat.md) · [监控 API](docs/monitoring-center.md)
- [账号切换](docs/account-switching.md) · [OAuth 契约](docs/account-oauth-gateway-contracts.md)
- [质量检测](docs/model-quality.md) · [能力目录](docs/model-capabilities.md) · [兼容性证据](docs/provider-compatibility-matrix.md)
- [请求头](docs/backend-request-headers.md) · [原版 Skill](docs/original-skill-library.md) · [SQLite](docs/sqlite-storage.md)
- [Chrome 扩展](browser-extension/README.md) · [Codex 排障](docs/troubleshoot-codex.md) · [贡献适配器](docs/adapter-contribution.md)

```bash
python -m pip install -r requirements-dev.txt
python scripts/check.py
```

需 Node.js 做 JS 语法检查；浏览器测试另需 Playwright/浏览器（见 `requirements-browser.txt`）。测试使用隔离 HOME、mock/loopback，并阻止非本机网络。无浏览器运行时部分用例可能跳过；通过测试不等于真实供应商、付费媒体或所有客户端实测通过。

Python + Flask · 原生 JavaScript · SQLite · 插件式适配器。主项目使用 [Apache 2.0](LICENSE)，第三方资源保留原许可证。
