# literature-digest v2 · 0.2.0-beta1（阶段性发布，供自测）

基线：上一次提交（2026-11-17）之后约三周的累积改动，一并收口。

## 这一版有什么

| 方向 | 内容 |
|---|---|
| Telegram 命令机器人 | 在命令群里直接说/打字即可执行 `/api/v1/exe` 的命令；平台无关的 Channel 抽象（Telegram 已接，Discord/企业微信留口）。 |
| AI 聊天话题 | 对一篇文献说"想聊一下"，机器人为它开一个独立的话题并附跳转链接；闲置 30 分钟收口。 |
| 话题记录与删除 | 新增统一的 `rooms` 表（意图话题 + 聊天话题）；REST：`rooms`（列出）、`rooms-rm`（真正删 Telegram 话题，需 `confirm=true`）、`chatroom`（登记）。 |
| 推送路由 | 研究意图可选推送到哪几个目的地（Telegram / Apprise），不选则跟随默认。 |
| 命令表 | `/api/v1/exe` 共 44 条命令，`GET /api/v1/exe` 列出全部及参数。 |
| 其它 | PDF 全文分块与检索、标签分组整理、NIH Reporter 数据源、浏览器扩展改进；旧的 reports 孤儿代码已删除。 |

## 升级步骤

1. 备份数据库：`cp data/dev.sqlite3 data/dev.sqlite3.bak-$(date +%F)`
2. `alembic upgrade head`（head = `d4e5f6a7b8c9`；会把 `intent_topics` 旧表删掉，数据已在 `rooms`，回滚会重建）
3. 重启服务：`literature-digest-bot`、`literature-digest-worker`（以及 Web 本体）

## 已知限制（测试时请留意）

- **真实删 Telegram 话题（`rooms-rm`）没有在真群里验证过**，只有带假 Telegram 传输层的单元测试。首次使用请先在测试话题上试。
- Telegram 没有"列出全部话题"的接口，所以**只有机器人登记过的话题才能通过 API 删除**；此前手动或旧版本建的聊天话题要在群里手动删。
- 机器人收到消息后到回复之间没有"处理中"提示，慢的命令会让人以为没反应。
- 桌面端暂无"AI 控制"页（计划在 beta2：新增 `web` 渠道，复用同一个 Agent）。
- 规则 7（任一 adapter/feature 可删）只在代码副本里验证过，没有在真实目录里原样跑，因为它会挪动真实目录。

## 验证状态

- 全量 pytest：3500 个通过，0 失败
- `scripts/lint.sh` 规则 1–7（在副本中）全绿；`ruff check .` 通过；迁移与模型结构一致（`scripts/check_schema_matches_migrations.py`）。
