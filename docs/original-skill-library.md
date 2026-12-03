# 原版 GitHub Skill 库

2026-11-22 收录 78 个原版 Skill。旧的 61 条角色扮演提示词和 5 个中文摘要已从当前目录替换；用户保存的自定义模板保留，44 道中文质量题可单独筛选（原24道及新增20道公开基准改编题）。

| 来源 | 收录 | Stars 查询快照 | 固定提交 |
| --- | ---: | ---: | --- |
| [obra/superpowers](https://github.com/obra/superpowers) | 15 | 323,628 | `22f0b463e7a5e579904dd6211a520321035526f7` |
| [coreyhaines31/marketingskills](https://github.com/coreyhaines31/marketingskills) | 53 | 61,862 | `5b2b400eec1e7e1cec76245a715d0b0d4fd2a9c1` |
| [anthropics/skills](https://github.com/anthropics/skills) | 10 | 198,431 | `e4bb5d960d87126ff3b3a8af1a104b7db67560ba` |

收录包括系统调试、测试驱动开发、计划编写、代码审查、前端设计、MCP 构建、网页测试、SEO 审计、文案、定价、客户调研等。Stars 属于仓库，不是单个 Skill 的评分。

全部 78 个 Skill 配有中文名称和用途介绍，展示翻译独立存放在 `static/prompt-library/zh-CN.json`。卡片和对话选择器同时显示中文名称与原英文名，支持按中文名称、用途介绍或英文名搜索；详情保留原版正文。2026-11-22 已验证 78/78 覆盖率、浏览器中文搜索及详情显示。

`scripts/build_skill_catalog.py` 从固定 GitHub 提交读取文件，原样打包 Skill 目录及许可证。没有运行下载的脚本。每个目录在 `static/prompt-library/packages/` 有一个 ZIP，目录和文件的 SHA-256 保存在 `catalog.json` 中。界面显示来源、Stars 查询日期、文件清单和下载链接。

安装到 Claude Code/Codex CLI 时保持原始目录名、SKILL.md frontmatter 和配套文件，不将正文改写成摘要。重复安装相同内容可重复执行；目标目录有不同内容或用户编辑时拒绝覆盖。跨 Skill 的依赖、外部工具、服务凭证和运行时由目标引擎提供；安装文件通过不代表第三方运行环境已经就绪。

网页对话加载完整 SKILL.md 及同目录内的 Markdown 参考资料，作为会话指令发送。网页不执行 Shell、浏览器自动化或 MCP 操作；需要这些工具的流程应安装到相应引擎使用。超过 150,000 字符的指令与参考资料包仅提供安装与下载。质量题保持题面，不附答案。

验证：`tests/test_original_skills.py` 校验全部包、正文与参考文件、两种引擎的完整安装和手改冲突、四种对话协议的指令字段；`tests/check_prompt_chat_browser.py` 验证原版正文查看、ZIP 下载及回环 Responses 实收完整 Skill 和参考资料。
