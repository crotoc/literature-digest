# literature-digest v2 · 0.2.0-beta2

在 beta1 之上：

| 内容 | 说明 |
|---|---|
| 桌面「AI 控制」页（`/ai`） | 和 Telegram 机器人同一个 Agent、同样的口语指令；命令栏 + 每场「聊文献」一个会话标签；确认按钮、删除会话。页面与 Agent 经收发箱（`ai_control_*` 两张表）交接，需要 `literature-digest-bot` 服务在运行。 |
| 日志脱敏 | `httpx` 日志里的 Telegram 机器人令牌统一打码（`/bot<已隐藏>`）。**此前写进日志的旧令牌建议在 BotFather 重新生成。** |
| 其它 | `ruff` 行宽 120、迁移 `d4e5f6a7b8c9`（删 `intent_topics`）、`e5f6a7b8c9d0`（收发箱表）。 |

## 升级

1. 备份数据库；2. `alembic upgrade head`（head = `e5f6a7b8c9d0`）；3. 重启 `literature-digest-bot`。

## 已知限制

- 桌面和 Telegram 此时是**两个独立的对话**（各一个 Agent、各自的记忆和会话）；打通为同一份对话记录在 beta3。
- 调度线程单线程顺序处理；页面 1.5 秒轮询。
- 真实 Telegram 删话题仍未在真群里验证；beta1 的其它限制仍适用。

## 验证

全量 pytest 3522 通过；lint 规则 1–7（副本）全绿；`ruff` 通过；迁移与模型结构一致。
