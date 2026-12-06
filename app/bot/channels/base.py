"""聊天平台适配器的接口。

命令机器人的脑子（`app/bot/agent.py`）不认识任何平台：它只收 `Event`、调 `send`。
每个平台（Telegram、以后的 Discord/企业微信…）写一个实现了 `Channel` 的类放进本包，
再在 `channels/__init__.py` 的 `make_channel` 里按目的地类型登记。

约定：
- **白名单在通道里做**：`poll()` 只吐出「来自已配置的那个频道/群」的事件，其它一律吞掉。
- **room（房间）**：一场对话的平台无关标识。不支持分房间的平台 `supports_rooms=False`，
  所有消息的 room 都是 `None`，Agent 自动退化成单频道模式。
- **按钮可降级**：平台没有按钮时，`send` 把按钮渲染成文字提示（例如「回复 确认 xxxx」），
  用户的回复再以 `Event(kind="button")` 的形式回来。
"""

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass
from typing import Any, Protocol

Buttons = list[list[tuple[str, str]]]  # 行 → (标签, 回调数据)


class ChannelError(Exception):
    """通道层的可重试错误（网络、平台限流等）；runner 记日志后退避重试。"""


@dataclass(frozen=True)
class Event:
    kind: str                      # "text" | "button"
    room: Hashable | None
    text: str = ""                 # kind=text：消息正文
    data: str = ""                 # kind=button：按钮回调数据
    ack: Any = None                # kind=button：通道自用的回执句柄（回应弹窗、撤掉按钮用）


class Channel(Protocol):
    name: str
    max_text: int                  # 单条消息字数上限
    supports_rooms: bool           # 能不能为每场聊天开独立房间
    command_room: Hashable | None  # 命令所在房间；不分房间 = None
    cursor: Any                    # 轮询游标（Telegram 的 offset 等），runner 负责持久化

    def poll(self, *, busy: bool) -> list[Event]: ...

    def send(self, text: str, buttons: Buttons | None = None, room: Hashable | None = None) -> None: ...

    def open_room(self, title: str) -> Hashable: ...

    def close_room(self, room: Hashable) -> None: ...

    def ack_button(self, event: Event, hint: str) -> None: ...
