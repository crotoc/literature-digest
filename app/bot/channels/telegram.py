"""Telegram 适配器：长轮询 `getUpdates`、按频道 id 白名单、话题 = room。

**白名单只认频道 id**：频道消息（`channel_post`）不带发送者，所以命令频道必须是
**私有、只有用户本人是管理员**的——这是安全前提，设置页里要写明。
"""

from __future__ import annotations

import logging

from adapters.delivery.telegram import (
    TelegramError,
    answer_callback,
    close_forum_topic,
    create_forum_topic,
    get_updates,
    remove_buttons,
    send_message,
)
from app.bot.channels.base import Buttons, ChannelError, Event

log = logging.getLogger(__name__)

IDLE_POLL_SECONDS = 25
BUSY_POLL_SECONDS = 3


def chat_matches(configured: str, chat: dict) -> bool:
    """这条消息来自配置的那个命令频道吗。配置可以是数字 id，也可以是 `@用户名`。"""
    wanted = (configured or "").strip()
    if not wanted:
        return False
    if wanted.startswith("@"):
        return f"@{chat.get('username') or ''}".lower() == wanted.lower()
    return str(chat.get("id")) == wanted


class TelegramChannel:
    name = "telegram"
    max_text = 3800

    def __init__(
        self, *, bot_token: str, chat_id: str, command_room: int | None = None, transport=None,
    ) -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.command_room = command_room
        self.transport = transport
        self.cursor: int | None = None

    @property
    def supports_rooms(self) -> bool:
        """命令目的地配了话题 id = 开了话题的群，才能给每场聊天开独立话题。"""
        return self.command_room is not None

    def poll(self, *, busy: bool) -> list[Event]:
        try:
            updates = get_updates(
                self.bot_token, offset=self.cursor,
                poll_seconds=BUSY_POLL_SECONDS if busy else IDLE_POLL_SECONDS, transport=self.transport,
            )
        except TelegramError as exc:
            raise ChannelError(f"getUpdates 失败：{exc}") from exc
        events: list[Event] = []
        for update in updates:
            self.cursor = update["update_id"] + 1
            event = self.translate(update)
            if event is not None:
                events.append(event)
        return events

    def translate(self, update: dict) -> Event | None:
        """一条 Telegram update → 平台无关的 Event；不属于命令频道的返回 None。"""
        callback = update.get("callback_query")
        if callback:
            message = callback.get("message") or {}
            if not chat_matches(self.chat_id, message.get("chat") or {}):
                return None
            return Event(
                "button", message.get("message_thread_id"), data=callback.get("data") or "",
                ack=(callback["id"], str(message["chat"]["id"]), message["message_id"]),
            )
        message = update.get("channel_post") or update.get("message") or {}
        if not message or not chat_matches(self.chat_id, message.get("chat") or {}):
            return None   # 话题层面的白名单在 `Agent.accepts`
        if (message.get("from") or {}).get("is_bot") or not message.get("text"):
            return None
        return Event("text", message.get("message_thread_id"), text=message["text"])

    def deliver(self, text: str, buttons: Buttons | None = None, room: int | None = None) -> int | None:
        """发一条消息，返回它在 Telegram 里的 `message_id`；失败抛 `ChannelError`。
        镜像线程要靠返回的 id 之后摘按钮，也要靠异常决定重试还是放弃。"""
        markup = None
        if buttons:
            markup = {"inline_keyboard": [
                [{"text": label, "callback_data": data} for label, data in row] for row in buttons
            ]}
        try:
            result = send_message(self.bot_token, chat_id=self.chat_id, text=text, reply_markup=markup,
                                  thread_id=room, transport=self.transport)
        except TelegramError as exc:
            raise ChannelError(str(exc)) from exc
        return (result or {}).get("message_id")

    def send(self, text: str, buttons: Buttons | None = None, room: int | None = None) -> None:
        try:
            self.deliver(text, buttons, room)
        except ChannelError as exc:
            log.warning("发消息失败：%s", exc)

    def clear_buttons(self, message_id: int) -> None:
        """摘掉某条消息上的按钮（在桌面上点过之后）；消息没了/已无按钮时静默。"""
        remove_buttons(self.bot_token, chat_id=self.chat_id, message_id=message_id, transport=self.transport)

    def open_room(self, title: str) -> int:
        return create_forum_topic(
            {"chat_id": self.chat_id}, bot_token=self.bot_token, name=title, transport=self.transport,
        )["message_thread_id"]

    def room_link(self, room: int) -> str | None:
        """话题的跳转链接（超级群 id 形如 -100xxxx → t.me/c/xxxx/话题id）；私有群没有别的入口。"""
        chat = str(self.chat_id)
        if not chat.startswith("-100"):
            return None
        return f"https://t.me/c/{chat[4:]}/{room}"

    def close_room(self, room: int) -> None:
        close_forum_topic(bot_token=self.bot_token, chat_id=self.chat_id, thread_id=room,
                          transport=self.transport)

    def ack_button(self, event: Event, hint: str) -> None:
        callback_id, chat_id, message_id = event.ack
        try:
            answer_callback(
                self.bot_token, callback_query_id=callback_id, text=hint, transport=self.transport)
            remove_buttons(self.bot_token, chat_id=chat_id, message_id=message_id, transport=self.transport)
        except TelegramError:
            pass
