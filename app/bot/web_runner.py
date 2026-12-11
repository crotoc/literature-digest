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
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from app.bot.agent import Agent, ChatMode
from app.bot.channels import ChannelError, WebChannel
from app.bot.config import BotConfig, get_bot_settings
from app.bot.exe_client import ExeClient
from app.bot.memory import DbMemory
from app.bot.runner import AccountBot, ensure_api_token
from app.shell.tenant import scan_accounts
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
from infra.db import SessionFactory, bind_account

log = logging.getLogger(__name__)

LOOP_SECONDS = 1.0
EVICT_SECONDS = 600


#: 同时生成中的回答上限（一个回答占一个线程，多半在等 AI 服务）
WORKER_THREADS = 8


class Lanes:
    """每个会话一条队：**会话内按先后，会话之间并行**——一场聊天在等 AI 回答时，命令栏和别的聊天照常处理。
    `executor=None` 就地执行（测试和单线程场景）。"""

    def __init__(self, executor, run) -> None:
        self._executor = executor
        self._run = run
        self._lock = threading.Lock()
        self._queues: dict[int | None, deque] = {}
        self._running: set = set()

    def submit(self, room: int | None, event) -> None:
        with self._lock:
            self._queues.setdefault(room, deque()).append(event)
            if room in self._running:
                return
            self._running.add(room)
        if self._executor is None:
            self._drain(room)
        else:
            self._executor.submit(self._drain, room)

    def _drain(self, room: int | None) -> None:
        while True:
            with self._lock:
                queue = self._queues.get(room)
                if not queue:
                    self._queues.pop(room, None)
                    self._running.discard(room)
                    return
                event = queue.popleft()
            try:
                self._run(event)
            except Exception:  # noqa: BLE001 — 一条消息出错不能让这条队停摆
                log.exception("处理桌面消息出错")

    def active(self) -> set:
        with self._lock:
            return set(self._running)


class WebSession(AccountBot):
    """一个账号在桌面页上的 Agent。继承 `AccountBot` 只为复用组装逻辑，不当线程启动。"""

    STATE_PREFIX = "web_state"

    def __init__(
        self, account_id: int, idle_minutes: int, *, exe=None, mirror_lookup=None, executor=None, **kwargs: Any,
    ) -> None:
        super().__init__(BotConfig(account_id, 0, idle_minutes), **kwargs)
        self.channel = WebChannel(account_id, mirror_lookup=mirror_lookup)
        if exe is None:   # 测试可以直接注入假的 exe
            token = ensure_api_token(account_id, self.api_base, transport=self.exe_transport)
            exe = ExeClient(self.api_base, token, transport=self.exe_transport)
        self.agent: Agent = self._make_agent(exe, self.channel, self._load_state(self.channel))
        self.lanes = Lanes(executor, self._process)
        self.agent.active_rooms = self.lanes.active
        self._state_lock = threading.Lock()
        self.last_active = time.time()

    def _memory(self):
        """记在命令栏这一栏的消息表里：桌面和 Telegram 同一个 Agent、同一份记忆，重启和闲置回收都不丢。"""
        return DbMemory(self.config.account_id)

    def _new_topic(self):
        def cut() -> None:
            with SessionFactory() as db:
                bind_account(db, self.config.account_id)
                post_topic_break(db, account_id=self.config.account_id)
                db.commit()

        return cut

    def _update_directory(self) -> None:
        """处理完消息后：把收口的对话切段进目录，顺手给一段还没卡片的写卡片（一次最多一段，不拖慢回话）。"""
        account_id = self.config.account_id
        with SessionFactory() as db:
            bind_account(db, account_id)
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
                bind_account(db, account_id)
                note_describe_failure(db, account_id=account_id, segment_id=segment.id)
                db.commit()
            return
        with SessionFactory() as db:
            bind_account(db, account_id)
            set_segment_card(db, account_id=account_id, segment_id=segment.id, title=card.title,
                             summary=card.summary, tags=card.tags)
            db.commit()

    def _describer(self):
        account_id = self.config.account_id

        def describe(dialogue: str):
            with SessionFactory() as db:
                bind_account(db, account_id)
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
            bind_account(db, self.config.account_id)
            try:
                room = get_room(db, account_id=self.config.account_id, room_id=room_id)
            except RoomNotFound:
                return
        if room.status == "open" and room.chat_thread_id is not None:
            self.agent.chats[room.id] = ChatMode(room.chat_thread_id, room.title, time.time())

    def step(self) -> None:
        """把收发箱里的新消息分到各会话的队里，再跑一次 Agent 的定时活（聊天空闲收口、任务观察）。
        给了线程池时本函数立即返回，不等任何一条回答生成完。"""
        try:
            events = self.channel.poll(busy=self.agent.busy())
        except ChannelError as exc:
            log.warning("%s", exc)
            return
        for event in events:
            self.last_active = time.time()
            self.lanes.submit(event.room, event)
        try:
            self.agent.tick()
        except Exception:  # noqa: BLE001
            log.exception("桌面 tick 出错")

    def _process(self, event) -> None:
        self.agent.room = event.room
        self._adopt_room(event.room)
        try:
            self._handle(self.agent, self.channel, event)
        except Exception:  # noqa: BLE001
            log.exception("处理桌面消息出错")
            self.agent.say("⚠️ 内部出错了，已记日志。", room=event.room)
        with self._state_lock:
            self._save_state(self.agent, self.channel)
        if event.room is None:
            try:
                self._update_directory()
            except Exception:  # noqa: BLE001 — 目录是附属功能，绝不影响回话
                log.exception("更新对话目录出错")
        self.last_active = time.time()

    def idle_for_eviction(self) -> bool:
        return (not self.lanes.active() and not self.agent.busy()
                and time.time() - self.last_active > EVICT_SECONDS)


def _fail_pending(account_id: int, reason: str) -> None:
    """Agent 建不起来（没令牌、API 不通…）：把待处理的消息消掉，回一句人话，别每秒重试刷屏。"""
    with SessionFactory() as db:
        bind_account(db, account_id)
        for row in claim_pending(db, account_id=account_id):
            post_agent_message(db, account_id=account_id, room_id=row.room_id, text=f"⚠️ {reason}")
        db.commit()


def run_web_dispatcher(stop: threading.Event, *, api_base: str, **transports: Any) -> None:
    sessions: dict[int, WebSession] = {}
    # 回答在线程池里生成：调度线程只管分发，账号之间、会话之间互不等待
    executor = ThreadPoolExecutor(max_workers=WORKER_THREADS, thread_name_prefix="agent")
    while not stop.is_set():
        try:
            with SessionFactory() as db:
                pending = scan_accounts(db, accounts_with_pending)
            for account_id in pending:
                if account_id in sessions:
                    continue
                try:
                    with SessionFactory() as db:
                        bind_account(db, account_id)
                        idle = get_bot_settings(db, account_id).idle_minutes
                    sessions[account_id] = WebSession(
                        account_id, idle, api_base=api_base, stop=stop, executor=executor, **transports)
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
    executor.shutdown(wait=False, cancel_futures=True)


__all__ = ["WebSession", "run_web_dispatcher"]
