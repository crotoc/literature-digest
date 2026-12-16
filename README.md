# ScholarMind · AI 文献助手

ScholarMind 是一个可以自己部署的文献管理工具：把论文收进文库，自动补全元数据、取全文、打标签；用 AI 对文献提问、初筛；还能按你关心的研究问题定时发现新文献。

📖 **使用手册**：<https://crotoc.github.io/literature-digest/docs/>

## 主要功能

| 功能 | 说明 |
|---|---|
| 文库 | 文件夹、标签、笔记、回收站，列表/卡片视图 |
| 导入导出 | 导入 BibTeX / RIS / JSON / Zotero 导出（可带附件）；导出 RIS、BibTeX、CSL-JSON、ZIP，可导出给 Zotero |
| 元数据补全 | 按 DOI / 标题到 Crossref、PubMed 补全作者、期刊、摘要 |
| 全文与 PDF | 自动取全文 PDF；服务器取不到的（机构订阅、人机验证）交给你浏览器里的扩展去取 |
| AI 助手 | 对文献提问、自动打标签、读摘要逐篇判断相关性（用你自己配置的 AI 服务） |
| 研究意图 | 用一句话描述研究问题，AI 编译成检索式，定时去 Crossref / PubMed 发现新文献，判为相关的才入库 |
| 只读分享 | 生成分享链接，别人不用账号就能浏览、导出 |
| 网盘与备份 | 连接 OneDrive / Google Drive / WebDAV，定时加密备份 |
| Telegram 与通知 | 研究意图的新文献推送到 Telegram / Discord / 企业微信等；在 Telegram 群里用自然语言下命令（命令机器人） |
| 邮件 | 配好 SMTP 后，分享链接可直接邮件发出 |
| 机构代理 | 用学校图书馆代理取有访问限制的 PDF |
| AI 控制页 | 网页版命令对话，和 Telegram 机器人是同一个脑子 |
| 命令接口 | 一个统一的 HTTP 接口，供脚本和自动化使用 |
| 多账号 | 支持自助注册，每个账号数据独立 |

## 快速开始

1. **部署**：见 [安装与部署](docs/00-install.md)。
2. **注册并登录**：打开站点的 `/register` 创建账号。
3. **配置 AI**：设置 → AI，新建一个连接（OpenAI、DeepSeek、Anthropic 或任何兼容接口的服务），填入你自己的 API key。AI 相关功能都要先做这一步，其余功能不依赖 AI。
4. **导入文献**：点 **＋Add**，导入 `.bib` / `.ris` / Zotero 导出文件。
5. 选中几篇文献，打开右侧 **AI 聊天** 提问。

完整说明见 [使用手册](docs/index.md)。

## 许可与反馈

项目源码在 [crotoc/literature-digest](https://github.com/crotoc/literature-digest)，问题和建议请到 Issues 提。
