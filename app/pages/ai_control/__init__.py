"""app/pages/ai_control：桌面「AI 控制」——和 Telegram 命令机器人同一个脑子、同样的口语指令。

页面本身不跑 Agent：消息写进 `domain/ai_control` 的收发箱，机器人进程里的
`app/bot/web_runner.py` 取走处理、把回复写回，这里的 JS 轮询读出来。所以**要让它能回话，
`literature-digest-bot` 服务必须在跑**（页面上会提示）。
"""

from .page import nav, router

__all__ = ["nav", "router"]
