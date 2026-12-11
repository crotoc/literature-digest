"""Telegram 这一侧：桌面对话的第二个显示窗口（不再有自己的 Agent）。

整个系统只有**一份对话记录**（`domain/ai_control` 的收发箱）和**一个 Agent**（`web_runner.py`）。
Telegram 只做两件事，各一个线程：

- **收**（`poll_once`）：长轮询 Telegram，把命令频道/话题里的话写进收发箱（来源 `telegram`）。
  话题 → 会话的对应在 `ai_control_rooms.telegram_thread_id`；不认识的话题一律丢弃（白名单）。
- **发**（`sweep`，每秒一次）：把收发箱里还没显示到 Telegram 的消息发出去——Agent 的回复，以及
  在桌面上说的话（前面加「🖥」）；为 `pending` 的会话建话题、聊完的会话关话题、桌面上点过的按钮摘掉。

所以谁说话、谁点按钮都只是往同一份记录里写，两边自然一致；Telegram 不可达时只是镜像晚到，
对话和 Agent 不受影响。
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

from app.bot.agent import split_message
from app.bot.channels import ChannelError, Event, TelegramChannel
from app.bot.config import BotConfig
from app.bot.runner import ERROR_BACKOFF_SECONDS, state_dir
from domain.ai_control import (
    RoomNotFound,
    get_room_by_topic,
    link_room,
    list_buttons_to_clear,
    list_unmirrored,
    mark_buttons_cleared,
    mark_mirrored,
    mark_topic_closed,
    note_mirror_failure,
    post_telegram_button,
    post_user_text,
    rooms_pending_topic,
    rooms_to_close_topic,
    unlink_telegram,
)
from domain.rooms import KIND_CHAT, set_room
from features.chat_delivery import destination_credentials
from infra.db import SessionFactory, bind_account

log = logging.getLogger(__name__)

SWEEP_SECONDS = 1.0
TELEGRAM_TEXT_LIMIT = 3800
_IGNORE = object()


def _is_gone(error: Exception) -> bool:
    """Telegram 说那个话题不存在了（被人在群里手动删了）。"""
    text = str(error).lower()
    return "thread not found" in text or "topic_id_invalid" in text or "topic not found" in text


class TelegramSurface(threading.Thread):
    def __init__(self, config: BotConfig, *, stop: threading.Event, telegram_transport=None) -> None:
        super().__init__(name=f"tg-{config.account_id}", daemon=True)
        self.config = config
        self.stop_event = stop
        self.tg_transport = telegram_transport
        self.channel: TelegramChannel | None = None
        self.destination = None

    # ── 组装 ────────────────────────────────────────────────────────────

    @property
    def _state_path(self):
        return state_dir() / f"state_{self.config.account_id}.json"

    def connect(self) -> None:
        with SessionFactory() as db:
            bind_account(db, self.config.account_id)
            destination, bot_token = destination_credentials(
                db, account_id=self.config.account_id, destination_id=self.config.destination_id)
        self.destination = destination
        self.channel = TelegramChannel(
            bot_token=bot_token, chat_id=str(destination.config.get("chat_id") or ""),
            command_room=destination.config.get("thread_id") or None, transport=self.tg_transport,
        )
        self.channel.cursor = self._saved_offset()

    def _bot_id(self) -> str:
        """机器人的编号（令牌冒号前那段，不是密码）。消息位置（offset）是按机器人各算各的。"""
        return self.channel.bot_token.split(":", 1)[0]

    def _saved_offset(self) -> int | None:
        """上次收到哪里了。**换了机器人就不能沿用**：offset 是每个机器人自己的计数，把老机器人的大数字
        交给新机器人，它那些编号更小的新消息会被当成「已读」整批跳过，而且没有任何报错。
        状态文件里记着是哪个机器人的；对不上就从头来，并马上改记成现在这个。"""
        try:
            data = json.loads(self._state_path.read_text())
        except (OSError, ValueError):
            return None
        saved_bot = data.get("bot_id")
        if saved_bot is not None and saved_bot != self._bot_id():
            log.warning("账号 %s 的命令机器人换了（%s → %s），忽略旧的消息位置记录",
                        self.config.account_id, saved_bot, self._bot_id())
            self._state_path.write_text(json.dumps({"offset": None, "bot_id": self._bot_id()}))
            return None
        if saved_bot is None:                       # 旧版本写的文件：认作现在这个机器人，补记下来
            self._state_path.write_text(json.dumps({"offset": data.get("offset"), "bot_id": self._bot_id()}))
        return data.get("offset")

    def _save_offset(self) -> None:
        self._state_path.write_text(json.dumps({"offset": self.channel.cursor, "bot_id": self._bot_id()}))

    # ── 收：Telegram → 收发箱 ───────────────────────────────────────────

    def _room_for(self, topic: int | None) -> Any:
        """Telegram 话题 → 会话 id（命令话题 → None）；不认识的话题 → `_IGNORE`。"""
        if topic == self.channel.command_room:
            return None
        if topic is None:
            return _IGNORE      # 开了话题的群里的「General」，不是命令话题
        with SessionFactory() as db:
            bind_account(db, self.config.account_id)
            room = get_room_by_topic(db, account_id=self.config.account_id, thread_id=topic)
        return room.id if room else _IGNORE

    def ingest(self, event: Event) -> None:
        account_id = self.config.account_id
        if event.kind == "text":
            room_id = self._room_for(event.room)
            if room_id is _IGNORE:
                return
            with SessionFactory() as db:
                bind_account(db, self.config.account_id)
                post_user_text(db, account_id=account_id, room_id=room_id, text=event.text,
                               origin="telegram", mirror=True)
                db.commit()
        elif event.kind == "button":
            hint = "执行中"
            try:
                with SessionFactory() as db:
                    bind_account(db, self.config.account_id)
                    post_telegram_button(db, account_id=account_id, tg_message_id=event.ack[2], data=event.data)
                    db.commit()
            except RoomNotFound:
                hint = "这个按钮已过期"
            self.channel.ack_button(event, hint)

    def poll_once(self) -> None:
        events = self.channel.poll(busy=False)
        for event in events:
            try:
                self.ingest(event)
            except Exception:  # noqa: BLE001
                log.exception("接收 Telegram 事件出错")
        if events:
            self._save_offset()

    # ── 发：收发箱 → Telegram ───────────────────────────────────────────

    def _create_topics(self) -> None:
        if not self.channel.supports_rooms:
            return
        account_id = self.config.account_id
        with SessionFactory() as db:
            bind_account(db, self.config.account_id)
            pending = rooms_pending_topic(db, account_id=account_id)
        for room in pending:
            try:
                topic = self.channel.open_room(room.title[:100])
            except ChannelError as exc:
                log.warning("建话题失败：%s", exc)
                continue
            except Exception as exc:  # noqa: BLE001
                log.warning("建话题失败：%s", exc)
                continue
            with SessionFactory() as db:
                bind_account(db, self.config.account_id)
                link_room(db, account_id=account_id, room_id=room.id, thread_id=topic,
                          destination_id=self.destination.id)
                # 登记进 rooms 表：之后 `rooms-rm` 才找得到这个话题、删得掉
                set_room(db, account_id, KIND_CHAT, room.chat_thread_id, self.destination.id, topic)
                db.commit()

    @staticmethod
    def render(message) -> str:
        if message.direction == "out":
            return message.body
        if message.kind == "button":
            return "🖥 在桌面上点了一个按钮"
        return f"🖥 {message.body}"

    def _mirror_messages(self) -> None:
        account_id = self.config.account_id
        with SessionFactory() as db:
            bind_account(db, self.config.account_id)
            items = list_unmirrored(db, account_id=account_id)
        blocked: set[int | None] = set()
        for item in items:
            message = item.message
            if message.room_id in blocked:
                continue
            if item.room_state == "pending":
                blocked.add(message.room_id)    # 话题还没建好，这场会话的消息先等着（保持顺序）
                continue
            if item.room_state != "linked":
                with SessionFactory() as db:
                    bind_account(db, self.config.account_id)
                    mark_mirrored(db, message_id=message.id)
                    db.commit()
                continue
            topic = self.channel.command_room if message.room_id is None else item.room_thread_id
            parts = split_message(self.render(message), TELEGRAM_TEXT_LIMIT)
            sent_id = None
            try:
                for index, part in enumerate(parts):
                    last = index == len(parts) - 1
                    sent_id = self.channel.deliver(part, message.buttons if last else None, topic)
            except ChannelError as exc:
                with SessionFactory() as db:
                    bind_account(db, self.config.account_id)
                    if message.room_id is not None and _is_gone(exc):
                        unlink_telegram(db, account_id=account_id, thread_id=topic)
                        mark_mirrored(db, message_id=message.id)
                    else:
                        gave_up = note_mirror_failure(db, message_id=message.id)
                        log.warning("镜像到 Telegram 失败（%s）：%s", "已放弃" if gave_up else "稍后重试", exc)
                    db.commit()
                if message.room_id is None or not _is_gone(exc):
                    break       # 保持先后顺序：这条没发出去，后面的也先别发
                continue
            with SessionFactory() as db:
                bind_account(db, self.config.account_id)
                mark_mirrored(db, message_id=message.id, tg_message_id=sent_id)
                db.commit()

    def _close_topics(self) -> None:
        account_id = self.config.account_id
        with SessionFactory() as db:
            bind_account(db, self.config.account_id)
            rooms = rooms_to_close_topic(db, account_id=account_id)
        for room in rooms:
            try:
                self.channel.close_room(room.telegram_thread_id)
            except Exception as exc:  # noqa: BLE001
                if not _is_gone(exc):
                    log.warning("关话题失败：%s", exc)
                    continue
            with SessionFactory() as db:
                bind_account(db, self.config.account_id)
                mark_topic_closed(db, account_id=account_id, room_id=room.id)
                db.commit()

    def _clear_buttons(self) -> None:
        account_id = self.config.account_id
        with SessionFactory() as db:
            bind_account(db, self.config.account_id)
            todo = list_buttons_to_clear(db, account_id=account_id)
        for message_id, tg_message_id in todo:
            self.channel.clear_buttons(tg_message_id)
            with SessionFactory() as db:
                bind_account(db, self.config.account_id)
                mark_buttons_cleared(db, message_id=message_id)
                db.commit()

    def sweep(self) -> None:
        """把收发箱里该显示到 Telegram 的都显示过去（建话题 → 发消息 → 关话题 → 摘按钮）。"""
        self._create_topics()
        self._mirror_messages()
        self._close_topics()
        self._clear_buttons()

    # ── 线程 ────────────────────────────────────────────────────────────

    def _sender_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.sweep()
            except Exception:  # noqa: BLE001 — 镜像线程不能因为一次抖动就死
                log.exception("镜像到 Telegram 出错")
            self.stop_event.wait(SWEEP_SECONDS)

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.connect()
                log.info("账号 %s 的 Telegram 窗口开始工作（收 + 镜像）", self.config.account_id)
                threading.Thread(target=self._sender_loop, name=f"{self.name}-sender", daemon=True).start()
                while not self.stop_event.is_set():
                    try:
                        self.poll_once()
                    except ChannelError as exc:
                        log.warning("%s", exc)
                        self.stop_event.wait(ERROR_BACKOFF_SECONDS)
                return
            except Exception:  # noqa: BLE001 — 配置/网络问题都不该让线程静默死掉
                log.exception("账号 %s 的 Telegram 窗口出错，稍后重试", self.config.account_id)
                self.stop_event.wait(ERROR_BACKOFF_SECONDS * 6)
