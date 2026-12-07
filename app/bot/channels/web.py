"""桌面「AI 控制」页的通道：不走任何聊天平台，收发都落在 `domain/ai_control` 的收发箱里。

页面把用户的话写进表，这里 `poll()` 取走并翻成 `Event`；Agent 的回复经 `send()` 写回表，
页面轮询读出来。房间 = 页面上的一个会话标签；`room=None` 是「命令」那一栏。
"""

from __future__ import annotations

import time

from app.bot.channels.base import Buttons, Event
from app.bot.config import MirrorTarget, mirror_target
from domain.ai_control import (
    bind_chat_thread,
    claim_pending,
    close_room,
    open_room,
    post_agent_message,
)
from infra.db import SessionFactory, bind_account

#: 「这个账号有没有开着 Telegram」每次发消息都要问；缓存几秒，设置页里开关一下很快就生效
MIRROR_CACHE_SECONDS = 10


class WebChannel:
    name = "web"
    max_text = 6000
    supports_rooms = True
    command_room = None
    #: 桌面会话不属于任何 Telegram 目的地，不往 `rooms` 表登记
    room_destination = None

    def __init__(self, account_id: int, *, mirror_lookup=None) -> None:
        self.account_id = account_id
        self.cursor = None
        self._lookup = mirror_lookup or self._db_lookup
        self._cached: tuple[float, MirrorTarget | None] | None = None

    def _db_lookup(self) -> MirrorTarget | None:
        with SessionFactory() as db:
            bind_account(db, self.account_id)
            return mirror_target(db, self.account_id)

    def mirror(self) -> MirrorTarget | None:
        """对话要不要同时显示到 Telegram（账号开着命令机器人才要）。"""
        now = time.time()
        if self._cached is None or now - self._cached[0] > MIRROR_CACHE_SECONDS:
            self._cached = (now, self._lookup())
        return self._cached[1]

    def poll(self, *, busy: bool) -> list[Event]:
        with SessionFactory() as db:
            bind_account(db, self.account_id)
            rows = claim_pending(db, account_id=self.account_id)
            db.commit()
        events = []
        for row in rows:
            if row.kind == "button":
                events.append(Event("button", row.room_id, data=row.body))
            else:
                events.append(Event("text", row.room_id, text=row.body))
        return events

    def send(self, text: str, buttons: Buttons | None = None, room: int | None = None) -> None:
        with SessionFactory() as db:
            bind_account(db, self.account_id)
            post_agent_message(db, account_id=self.account_id, room_id=room, text=text, buttons=buttons,
                               mirror=self.mirror() is not None)
            db.commit()

    def open_room(self, title: str) -> int:
        with SessionFactory() as db:
            bind_account(db, self.account_id)
            target = self.mirror()
            room = open_room(db, account_id=self.account_id, title=title,
                             mirror=target is not None and target.rooms)
            db.commit()
            return room.id

    def bind_room(self, room: int, chat_thread_id: int) -> None:
        """会话和「聊文献」会话绑上了：Telegram 那边的话题要凭它登记，之后才会去建话题。"""
        with SessionFactory() as db:
            bind_account(db, self.account_id)
            bind_chat_thread(db, account_id=self.account_id, room_id=room, chat_thread_id=chat_thread_id)
            db.commit()

    def room_link(self, room: int) -> str:
        """页面里的相对链接；前端把消息里的这个形状渲染成可点的跳转。"""
        return f"/ai?room={room}"

    def close_room(self, room: int) -> None:
        with SessionFactory() as db:
            bind_account(db, self.account_id)
            close_room(db, account_id=self.account_id, room_id=room)
            db.commit()

    def ack_button(self, event: Event, hint: str) -> None:
        """按钮在点击时页面就已隐藏，不需要平台那种弹窗回执。"""
