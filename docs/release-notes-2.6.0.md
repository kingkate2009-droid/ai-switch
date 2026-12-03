# AI Switch v2.6.0

本次整合 v2.5.0 后的本地功能开发：Key/工具配置管理、智能网关、对话媒体、监控、费用口径及 Chrome 签到扩展。三语 README 已按当前实现重写。

## 新增与改进

- **Cherry Studio / Cindy（#26）**：后端详情生成官方 v1 导入链接；Cindy 提供完整 JSON 文件回退。显式选择 Key、确认凭证导出、客户端二次确认；自动 Sync 跳过，不写客户端私有数据库。Cherry 不支持自定义 Header 的导入格式，因此排除该类 Key；Cindy 保留兼容端点、选中模型/别名和 Header。
- **更多工具配置**：Pi CLI、Factory Droid、Kilo、Charm Crush、Oh My Pi 及产品专用适配器。支持范围按官方格式和协议资格筛选，不代表全部客户端均已实机调用。
- **智能下游网关**：模型组合与独立客户端模型 ID、优先级/轮询/会话保持、错误语义与能力筛选、冷却、总截止时间、输出前回退；Chat/Responses/Messages/Gemini 协议转换、脱敏请求记录、预算与指标及支持工具的可逆网关配置。
- **对话**：逐 Key/组合目标搜索、四协议流、附件和本地 PDF/DOCX/XLSX 文字提取、图片/音频/视频能力路径、Markdown/工具卡片、HTML/SVG sandbox 预览、历史与多格式导出、视频任务持久引用/找回及 Moark/Gitee 任务适配。
- **监控中心**：引擎库存、网页对话服务端状态、OpenCode/Codex 原生元数据、供应商/Key 分层过滤、外部 Agent 登记/心跳/协作命令。其他引擎无原生采集器时明确显示限制。
- **费用统计**：Codex rollout 增量采集、稳定去重、事务追加；供应商实报/本地估算/历史来源未知分列；未计价缓存 Token 不冒充零费用或完整账单。模型费率目录可逐行编辑、覆盖、恢复及 JSON 导入。
- **Chrome 签到扩展**：复用当前 profile 的任务标签、站点权限确认、串行批量/五分钟截止、公告/验证码等待、点击持久标记、明确已签到识别、每日状态重置、方式/失败原因历史。
- **提示词和质量诊断**：78 个固定提交的原版 Skill 全包及许可证、中文检索；社区/快速/标准题库、异步进度、取消和证据说明。
- **可靠性**：SQLite 有界初始化/状态探针、隔离测试与 CI、后端协议/请求头/手动清单/别名保护；打包显式收集动态后端和账号适配器，并附带 Chrome 扩展目录。

## 升级与安装

- 升级前关闭旧进程并备份整个 `~/.ai-switch/` 及需要保护的客户端配置；主配置和 KV 状态使用 SQLite，不要仅备份旧 `data.json`。
- 源码推荐 Python **3.11+**。自动包目标：Windows x64、macOS arm64、Linux x64；macOS Intel 请源码运行或本机构建。
- PDF 提取需本机 Poppler，视频检查需 FFmpeg；桌面二进制不携带这两个系统工具，Docker 镜像包含。
- Chrome 扩展需在 `chrome://extensions` 手工加载/重新加载 `browser-extension/`，刷新 AI Switch 并确认站点权限；不能静默安装或授权。
- 费用/聊天历史/导入链接可能含敏感内容，分享前检查。Cindy/Cherry 导入链接及文件含明文 Key，Base64 不是加密。

## 验证与未完成边界

- 2026-12-03 本地 `python scripts/check.py`：**930 passed，1 条 loopback HTTPS TLS warning**；Python 编译、模板/静态 JS、487 个 CSS class 覆盖通过，provider plan 明确 `real_execution=false/network_requests_made=0`。
- 测试使用隔离存储、mock 或 loopback 上游；不等于真实供应商/媒体/操作系统深链接/客户端最终导入验收。真实 Cherry Studio/Cindy 安装环境验收仍需用户执行。
- OAuth 账号池执行/自动换号未启用；预览和元数据校验不是供应商授权。TRAE Work 桌面自动可逆写配置仍缺官方契约。多登录用户名/密码签到未完成，不能把 Key 级状态当成多登录账号功能。
- 尚有真实运行报价/预算/授权、原始问题证据或官方契约待补齐的开发验证事项；本次文档与发布不将未验证内容改记为完成。
- **已知未修复**：旧 provider 探测 session 关闭 TLS 证书验证（#11），若干旧适配器损坏配置处理/非原子写入问题仍开放。本次发布不批量关闭未验证 issue；请评估安全限制后使用。

构建状态和下载附件以 GitHub Actions / Release 页面实际结果为准；上述本地测试不是三平台二进制实机验收。
