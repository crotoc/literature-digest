# app/shell/migration

完整迁移包：整个实例（SQLite 一致性快照 + 文献文件 + 连接凭据）→ 一个口令加密的 `.smb` 文件，
导入到新环境即可用。命令行入口 `python -m app.migrate`（用法见该文件头）。

要点（细节在 `service.py` 文件头）：
- 凭据用本实例 `.env` 密钥加密存库，所以导出时换成一次性密钥、导入时再换成目标实例的密钥；
- 导入先验完（口令、整包完整性、每个文件的摘要）再换库，任何失败都不动目标库；旧库先改名备份；
- 不含 `bot_state/`（机器人令牌、Telegram 偏移量属于本机，新环境重新生成）；
- 目前只支持 SQLite；导入是离线操作（先停 web/worker/bot）。
- 之后：存到 `RemoteStore`（WebDAV/OneDrive）、定时快照备份、设置页里的导出下载。
