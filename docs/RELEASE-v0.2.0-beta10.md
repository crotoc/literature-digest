# v0.2.0-beta10

**完整迁移包**（口令加密，强制口令）与**存储后端协议**：

- `python -m app.migrate export|inspect|import`：整个实例（SQLite 一致性快照 + 文献文件 + 连接凭据）打成一个 `.smb` 文件；导入前可 `--dry-run` 预览，目标已有数据需 `--force`（旧库先改名备份），导入前先验完整个包再换库。连接凭据导出时换一次性密钥、导入时换成目标实例密钥，所以开发/生产密钥不同也能迁。
- 真实数据演练：85 账号/57 条凭据，换一套完全不同的密钥导入后全部解开；2.0 GB、428 个文献文件，导出 29 s、导入 27 s，文件清单逐一一致。
- 新增 `caps/sealedstream`（口令加密流）、`caps/remotestore` + `adapters/remote`（本地目录、WebDAV；已对真实 WebDAV 服务器验证）、`app/shell/migration`、`domain/connections.rewrap_secrets`、`infra.db.session_for_url`。
- 不含 `bot_state/`（机器人令牌与 Telegram 偏移量属本机，新环境重新生成）。目前只支持 SQLite；导入是离线操作（先停 web/worker/bot）。无新数据库迁移。
- 未做（后续）：存到 WebDAV/OneDrive、定时快照备份、设置页导出下载、REST 命令。
