"""桌面「AI 控制」页的后台：一个线程盯着收发箱，谁有新消息就替谁跑一个 Agent。

和 Telegram 那条线（`runner.py`，一个账号一个长轮询线程）的区别：桌面页没有「长轮询」可挂，
用户什么时候说话不知道，所以这里每秒看一眼「哪些账号有待处理消息」，**第一次有消息时才**
给那个账号建 Agent（令牌、规划器、聊天状态都复用 `AccountBot` 的那一套），之后只要它
还有聊天/排队任务在跑就留着，闲下来超过 `EVICT_SECONDS` 就丢掉（聊天状态已落盘，下次说话会恢复）。

单线程顺序处理：一个账号的规划/LLM 调用慢，会让别的账号多等几秒。当前是个人/小团队用法，
先接受；真有并发需求再改成一账号一线程。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from app.bot.agent import Agent, ChatMode
from app.bot.channels import ChannelError, WebChannel
from app.bot.config import BotConfig, get_bot_settings
from app.bot.exe_client import ExeClient
from app.bot.memory import DbMemory
from app.bot.runner import AccountBot, ensure_api_token
from domain.ai_control import (
    RoomNotFound,
    accounts_with_pending,
    claim_pending,
    get_room,
    note_describe_failure,
    post_agent_message,
    post_topic_break,
    segment_messages,
    segments_to_describe,
    set_segment_card,
    sync_segments,
)
from features.ai_enrichment import NO_AI_PROFILE_ERROR, default_ai_profile_id, resolve_ai_profile
from features.command_planner import PlannerError, describe_segment
from infra.db import SessionFactory

log = logging.getLogger(__name__)

LOOP_SECONDS = 1.0
EVICT_SECONDS = 600


class WebSession(AccountBot):
    """一个账号在桌面页上的 Agent。继承 `AccountBot` 只为复用组装逻辑，不当线程启动。"""

    STATE_PREFIX = "web_state"

    def __init__(
        self, account_id: int, idle_minutes: int, *, exe=None, mirror_lookup=None, **kwargs: Any,
    ) -> None:
        super().__init__(BotConfig(account_id, 0, idle_minutes), **kwargs)
        self.channel = WebChannel(account_id, mirror_lookup=mirror_lookup)
        if exe is None:   # 测试可以直接注入假的 exe
            token = ensure_api_token(account_id, self.api_base, transport=self.exe_transport)
            exe = ExeClient(self.api_base, token, transport=self.exe_transport)
        self.agent: Agent = self._make_agent(exe, self.channel, self._load_state(self.channel))
        self.last_active = time.time()

    def _memory(self):
        """记在命令栏这一栏的消息表里：桌面和 Telegram 同一个 Agent、同一份记忆，重启和闲置回收都不丢。"""
        return DbMemory(self.config.account_id)

    def _new_topic(self):
        def cut() -> None:
            with SessionFactory() as db:
                post_topic_break(db, account_id=self.config.account_id)
                db.commit()

        return cut

    def _update_directory(self) -> None:
        """处理完消息后：把收口的对话切段进目录，顺手给一段还没卡片的写卡片（一次最多一段，不拖慢回话）。"""
        account_id = self.config.account_id
        with SessionFactory() as db:
            sync_segments(db, account_id=account_id)
            db.commit()
            pending = segments_to_describe(db, account_id=account_id, limit=1)
            if not pending:
                return
            segment = pending[0]
            dialogue = "\n".join(f"{'用户' if m.direction == 'in' else '机器人'}：{m.body}"
                                 for m in segment_messages(db, account_id=account_id, segment_id=segment.id))
        try:
            card = self._describer()(dialogue)
        except Exception:  # noqa: BLE001 — 没配 AI/调用失败：保留首句标题，之后再试
            log.warning("账号 %s 写对话目录卡片失败", account_id, exc_info=True)
            with SessionFactory() as db:
                note_describe_failure(db, account_id=account_id, segment_id=segment.id)
                db.commit()
            return
        with SessionFactory() as db:
            set_segment_card(db, account_id=account_id, segment_id=segment.id, title=card.title,
                             summary=card.summary, tags=card.tags)
            db.commit()

    def _describer(self):
        account_id = self.config.account_id

        def describe(dialogue: str):
            with SessionFactory() as db:
                connection_id = default_ai_profile_id(db, account_id=account_id)
                if connection_id is None:
                    raise PlannerError(NO_AI_PROFILE_ERROR)
                provider, model, base_url, api_key = resolve_ai_profile(db, connection_id)
            return describe_segment(dialogue, provider=provider, model=model, api_key=api_key, base_url=base_url,
                                    transport=self.ai_transport, resolve=self.ai_resolve)

        return describe

    def _adopt_room(self, room_id: int | None) -> None:
        """这场会话绑着「聊文献」会话、但 Agent 还不知道（文献库面板建的、或 Agent 重建后状态文件里没有）：
        用户在里面说话时才接过来当聊天通道。不在闲着时就接，免得没人碰的会话被「闲置收口」写备注。"""
        if room_id is None or room_id in self.agent.chats:
            return
        with SessionFactory() as db:
            try:
                room = get_room(db, account_id=self.config.account_id, room_id=room_id)
            except RoomNotFound:
                return
        if room.status == "open" and room.chat_thread_id is not None:
            self.agent.chats[room.id] = ChatMode(room.chat_thread_id, room.title, time.time())

    def step(self) -> None:
        """处理收发箱里的新消息，再跑一次 Agent 的定时活（聊天空闲收口、任务观察）。"""
        try:
            events = self.channel.poll(busy=self.agent.busy())
        except ChannelError as exc:
            log.warning("%s", exc)
            return
        for event in events:
            self.last_active = time.time()
            self._adopt_room(event.room)
            try:
                self._handle(self.agent, self.channel, event)
            except Exception:  # noqa: BLE001
                log.exception("处理桌面消息出错")
                self.agent.say("⚠️ 内部出错了，已记日志。", room=event.room)
        if events:
            self._save_state(self.agent, self.channel)
            try:
                self._update_directory()
            except Exception:  # noqa: BLE001 — 目录是附属功能，绝不影响回话
                log.exception("更新对话目录出错")
        try:
            self.agent.tick()
        except Exception:  # noqa: BLE001
            log.exception("桌面 tick 出错")

    def idle_for_eviction(self) -> bool:
        return not self.agent.busy() and time.time() - self.last_active > EVICT_SECONDS


def _fail_pending(account_id: int, reason: str) -> None:
    """Agent 建不起来（没令牌、API 不通…）：把待处理的消息消掉，回一句人话，别每秒重试刷屏。"""
    with SessionFactory() as db:
        for row in claim_pending(db, account_id=account_id):
            post_agent_message(db, account_id=account_id, room_id=row.room_id, text=f"⚠️ {reason}")
        db.commit()


def run_web_dispatcher(stop: threading.Event, *, api_base: str, **transports: Any) -> None:
    sessions: dict[int, WebSession] = {}
    while not stop.is_set():
        try:
            with SessionFactory() as db:
                pending = accounts_with_pending(db)
            for account_id in pending:
                if account_id in sessions:
                    continue
                try:
                    with SessionFactory() as db:
                        idle = get_bot_settings(db, account_id).idle_minutes
                    sessions[account_id] = WebSession(
                        account_id, idle, api_base=api_base, stop=stop, **transports)
                except Exception as exc:  # noqa: BLE001
                    log.exception("账号 %s 的桌面 AI 控制起不来", account_id)
                    _fail_pending(account_id, f"AI 控制后台没能启动：{exc}")
            for account_id, session in list(sessions.items()):
                session.step()
                if session.idle_for_eviction():
                    del sessions[account_id]
        except Exception:  # noqa: BLE001 — 调度线程不能因为一次数据库抖动就死
            log.exception("桌面 AI 控制调度出错")
        stop.wait(LOOP_SECONDS)


__all__ = ["WebSession", "run_web_dispatcher"]
