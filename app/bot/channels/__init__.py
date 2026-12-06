"""聊天平台适配器。新增一个平台 = 加一个实现 `Channel` 的模块 + 在 `make_channel` 里登记。"""

from __future__ import annotations

from app.bot.channels.base import Buttons, Channel, ChannelError, Event
from app.bot.channels.memory import MemoryChannel
from app.bot.channels.telegram import TelegramChannel, chat_matches
from app.bot.channels.web import WebChannel

__all__ = [
    "Buttons", "Channel", "ChannelError", "Event", "MemoryChannel", "TelegramChannel", "WebChannel", "chat_matches",
]
