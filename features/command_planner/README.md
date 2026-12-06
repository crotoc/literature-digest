# features/command_planner

把一句口头话 + 当前命令表，翻成「下一步该跑哪条 exe 命令」。给 Telegram 命令机器人
用（见 `refs/telegram-bot-design.md`），但本模块不认识 Telegram/REST/连接。

## 对外表面

- `plan_command(text_messages, commands, *, provider, model, api_key, base_url=None, transport=None, resolve=None) -> Plan`
- `Plan(action: "run"|"reply", cmd, params, say)`
- `PlannerError(AppError, 502)`

## 要点

- **一次一步**：多步任务由调用方循环，把命令结果接在 `messages` 后面再规划。
- **不判安全**：命令是否存在/参数是否合法/要不要确认全由 `/api/v1/exe` 把关，报错原文喂回模型自己改。
- 命令表由调用方传入（来自 `app/api/v1/exe._TABLE` 的 `_describe`），本模块不存第二份清单。
- 不 import 其它 feature / domain。
