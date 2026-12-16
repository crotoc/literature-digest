# ScholarMind · AI 文献助手

可以自己部署的文献管理工具（服务端 + 浏览器扩展）：把论文收进文库，自动补全元数据、取全文、打标签；用 AI 对文献提问、初筛；还能按你关心的研究问题定时发现新文献。

📖 **使用手册**：<https://crotoc.github.io/literature-digest/docs/>（源文件在 `gh-pages` 分支）

## 主要功能

- **文库**：文件夹、标签、笔记、回收站；导入 BibTeX / RIS / JSON / Zotero 导出（可带附件），导出 RIS / BibTeX / CSL-JSON，可导出给 Zotero
- **元数据与全文**：按 DOI / 标题到 Crossref、PubMed 补全；自动取 PDF，取不到的交给你浏览器里的扩展（机构登录、人机验证）
- **AI**：对文献提问、自动打标签、读摘要逐篇判断相关性；用你自己配置的 AI 服务（OpenAI、DeepSeek、Anthropic 或兼容接口）
- **研究意图**：一句话描述研究问题，AI 编译成检索式，定时检索、判断相关性，相关的才入库并推送
- **推送与机器人**：Telegram / Discord / 企业微信等；在 Telegram 群里用自然语言下命令
- **分享与备份**：只读分享链接；连接 OneDrive / Google Drive / WebDAV，定时加密备份，附件可存到自己的网盘
- **多账号**：自助注册，每个账号数据独立

## 部署

见使用手册的 [安装与部署](https://crotoc.github.io/literature-digest/docs/00-install.html)。需要同时运行三个进程：网页（`uvicorn app.main:app`）、后台 worker（`python -m app.worker`，导入、取全文、AI 任务都靠它）、可选的 Telegram 机器人（`python -m app.bot`）。`docker-compose.prod.yml` 是作者自己的生产部署，域名和网络需要按你的环境修改，配置放 `.env.prod`（不进 git）。

## 版本与分支

- `main`：开发线
- `release`：生产版，只从这里构建；每次发布打 tag 并在 `docs/RELEASE-<版本>.md` 写发布说明
- `gh-pages`：使用手册

当前生产版 `v0.2.0-beta14`，见 [发布说明](docs/RELEASE-v0.2.0-beta14.md)。问题和建议请到 Issues 提。

---

# 开发说明

## 分层（机械判定，无解释空间）

| 判定 | 归属 |
|---|---|
| 有自己的表 | `domain/` |
| 可插拔、同类多实现、删一个其余全绿 | `adapters/` |
| 无表、单一技术能力、纯函数或纯 IO | `caps/` |

`features/` 是超模块（组合 caps + domain + adapters），`app/` 只做装配。

## 开发

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env     # 改 APP_SECRET_KEY
scripts/dev-server.sh    # http://127.0.0.1:18002
scripts/lint.sh          # 7 条依赖方向检查
scripts/test.sh          # 全量，4 进程并行，约 2 分钟（`pytest` 串行约 5 分钟）
pytest 路径/文件.py      # 只改了一处时跑这个，更快
```
