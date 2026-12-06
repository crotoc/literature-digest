# app/bot —— Telegram 命令机器人

设计与理由：Obsidian `Work/Project/literature-digest/refs/telegram-bot-design.md`。
在一个**私有 Telegram 频道（或开了话题的群）**里口头下命令 → LLM 翻成 `/api/v1/exe` 命令 → 结果回频道。

## 进程与开关

- `python -m app.bot`（`deploy/literature-digest-bot.service`），**独立进程**，每 30 秒读一次配置。
- 开关/命令频道/聊天空闲超时在**设置页「Telegram」分区的「命令机器人」卡片**（目的地本身在同一分区上面那张「Telegram 目的地」卡片里管理），存账号级设置 `telegram_bot.{enabled,destination_id,idle_minutes}`（`config.py`）。一个账号都没开时进程空转。
- 命令频道 = 一条 `telegram_destination` 连接（复用已有 bot 的 token + chat_id，可带 `thread_id`），**不新建机器人**。
- 唯一环境变量 `BOT_API_BASE`（默认 `http://127.0.0.1:18002`，同机走回环）。
- bot 自己的 API 令牌（名字 `telegram-bot`）首次启动自动发，明文存 `data/bot_state/api_token_<账号>`（0600）；失效自动重发。
- 轮询偏移和聊天模式存 `data/bot_state/state_<账号>.json`：重启不重放已处理消息、聊到一半重启不丢聊天通道。排队任务的观察不持久化（重启后丢，网页上看）。

## 分层

| 文件 | 职责 |
|---|---|
| `agent.py` | **纯逻辑**：一条消息 → 规划循环（一次一步，最多 6 步）/ 聊天通道 / 排队任务观察。`exe`、`planner`、`send` 全注入，无网络无数据库 |
| `channels/` | **聊天平台适配器**。`base.py` 定义 `Channel` 接口（`poll`/`send`/`open_room`/`close_room`/`ack_button`、`max_text`、`supports_rooms`）和平台无关的 `Event`；`telegram.py` 是首个实现（长轮询、**频道 id 白名单**、话题 = room）；`memory.py` 是测试用的纯内存通道 |
| `runner.py` | 进程层：每账号一个线程、令牌、状态落盘、按目的地类型造通道（`_make_channel`）、把通道事件喂给 `Agent` |

**加一个平台**：在 `channels/` 加一个实现 `Channel` 的模块，在 `AccountBot._make_channel` 登记。Agent 不用改：不分房间的平台 `supports_rooms=False` 自动退化成单频道；没有按钮的平台由 `send` 把按钮渲染成文字（回复「确认 xxxx」）并以 `Event(kind="button")` 回传。
| `exe_client.py` | 调 `/api/v1/exe` 的最小客户端——**bot 的全部业务能力都从这里过** |
| `config.py` | 读写 `telegram_bot` 账号设置 |

规划用 `features/command_planner`（把命令表 + 对话翻成下一步）；命令表来自 `GET /api/v1/exe`，bot 不存第二份清单，所以新增的 cmd 自动可用。

## 安全

- 白名单只认**频道/群 id**（频道消息不带发送者）→ 频道必须私有、只有本人是管理员。
- 命令分级来自命令表的 `level`（`read`/`write`/`irreversible`，由 `writes`/`confirm` 推出）。`irreversible` **一律先发确认按钮**，点了才带 `confirm=true`；规划器自己给的 `confirm` 参数会被丢掉。
- 取全文遇到 `blocked`（等人）或 `awaiting`（等浏览器扩展/SSO）**只通知并停止**，不替用户处理。
- 令牌不进日志、不进聊天。

## 话题模式（推荐）

命令频道是**开了话题的群**里的一个话题（目的地配了 `thread_id`）时：

- 设置页「一键：在推送群里自动新建命令话题」用 `createForumTopic` 建好命令话题，复用推送群和 bot，不动推送目的地。
- bot 只认**命令话题**和**进行中的聊天话题**里的消息（`Agent.accepts`）；推送话题、General、别的话题一律不理。
- 每次「聊聊 xxx」自动 `createForumTopic` 开一个以文献标题命名的话题，聊天全在里面（命令话题只留一句提示）；可同时开好几场，互不串。
- 「聊完了」/空闲超时 → 摘要和标签按钮发在那个话题里，命令话题收到一句完成提示，然后 `closeForumTopic` 关掉（保留历史）。
- 需要 bot 有「管理话题」权限；建话题失败会把原因喂回规划器告诉用户。
- 普通频道（无话题）仍是**单通道模式**：同一时刻一场聊天。

## 聊天通道

规划器用虚拟命令 `chat_start`（term, question）进入；之后每句话直接是 `exe chat`（同一张 `ChatThread` 表，网页聊天页可见），不再过规划器。`聊完了`/`/end` 或空闲超时 → `exe chatend`：摘要**追加**进文献备注（同一会话重复收尾原地替换，不覆盖用户原笔记）+ 建议标签按钮（点了走 `exe chattag`）。

## 已知限制

- 没有读取 AI 点评正文的 exe 命令（只能在网页看）。
- 按标题导入的文献只有标题/作者/期刊/年份（PubMed esummary 没有摘要），没有 PDF 时聊天只能依据这些——先取全文或补元数据。
- 观察中的排队任务重启后丢失。
