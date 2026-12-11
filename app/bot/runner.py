"""命令机器人的进程层：Agent 的组装（`AccountBot`）+ 开着 Telegram 的账号的监督线程。

整个系统一份对话记录、一个 Agent：Agent 跑在 `web_runner.py`（桌面和 Telegram 共用），
Telegram 只是它的第二个显示窗口（`telegram_surface.py`）。这里负责「接真东西」的活：
给 bot 自己要一个 API 令牌（`ensure_api_token`）、造规划器和 Agent（`AccountBot`，被
`web_runner.WebSession` 继承）、落聊天模式（重启不丢聊天通道）、监督 Telegram 窗口线程。

白名单（只认配置的那个频道）在通道里做，见 `channels/telegram.py`。
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

from app.bot.agent import Agent, ChatMode
from app.bot.channels import Channel, Event
from app.bot.config import BotConfig, load_active_configs
from app.bot.exe_client import ExeClient
from app.bot.memory import ListMemory
from domain.accounts import create_api_token, list_api_tokens, revoke_api_token
from features.ai_enrichment import NO_AI_PROFILE_ERROR, default_ai_profile_id, resolve_ai_profile
from features.command_planner import PlannerError, plan_command, summarize_dialogue
from infra.config import settings
from infra.db import SessionFactory, bind_account

log = logging.getLogger(__name__)

TOKEN_NAME = "telegram-bot"
CONFIG_REFRESH_SECONDS = 30
ERROR_BACKOFF_SECONDS = 5


def state_dir() -> Path:
    path = settings().blob_root.parent / "bot_state"
    path.mkdir(parents=True, exist_ok=True)
    return path


def ensure_api_token(account_id: int, api_base: str, *, transport=None) -> str:
    """bot 自己的 API 令牌：明文存在 `data/bot_state/` 下（0600）。读出来的令牌
    校验失败（被吊销/换库）就吊销旧的同名令牌、重新发一个。**用户不用手动建令牌。**
    """
    path = state_dir() / f"api_token_{account_id}"
    if path.exists():
        token = path.read_text().strip()
        try:
            ExeClient(api_base, token, transport=transport).commands()
            return token
        except Exception:  # noqa: BLE001 — 任何失败都走重发
            log.info("账号 %s 的 bot 令牌失效，重发", account_id)
    with SessionFactory() as db:
        bind_account(db, account_id)
        for old in list_api_tokens(db, account_id):
            if old.name == TOKEN_NAME and not old.revoked:
                revoke_api_token(db, old.id, account_id=account_id)
        _dto, plaintext = create_api_token(db, account_id, name=TOKEN_NAME)
        db.commit()
    path.write_text(plaintext)
    path.chmod(0o600)
    return plaintext


class AccountBot:
    """一个账号的 Agent 组装件：规划器、聊天状态落盘、`_make_agent`、`_handle`。
    不是线程；`web_runner.WebSession` 继承它来跑真正的 Agent。"""

    #: 状态文件名前缀（`web_runner` 的子类用 `web_state`，Telegram 窗口自己存收信偏移用 `state`）
    STATE_PREFIX = "state"

    def __init__(
        self, config: BotConfig, *, api_base: str, stop: threading.Event,
        telegram_transport=None, exe_transport=None, ai_transport=None, ai_resolve=None, planner=None,
    ) -> None:
        self.config = config
        self.api_base = api_base
        self.stop_event = stop
        self.tg_transport = telegram_transport
        self.exe_transport = exe_transport
        self.ai_transport = ai_transport
        self.ai_resolve = ai_resolve
        self.planner_override = planner

    # ── 持久化（轮询偏移 + 聊天模式）──────────────────────────────────────

    @property
    def _state_path(self) -> Path:
        return state_dir() / f"{self.STATE_PREFIX}_{self.config.account_id}.json"

    def _load_state(self, channel: Channel) -> dict[int | None, ChatMode]:
        try:
            data = json.loads(self._state_path.read_text())
        except (OSError, ValueError):
            return {}
        channel.cursor = data.get("offset")
        out: dict[int | None, ChatMode] = {}
        for entry in data.get("chats") or []:
            out[entry["topic"]] = ChatMode(entry["thread_id"], entry["title"], entry["last_activity"])
        return out

    def _save_state(self, agent: Agent, channel: Channel) -> None:
        data = {
            "offset": channel.cursor,
            "chats": [
                {"topic": topic, "thread_id": c.thread_id, "title": c.title, "last_activity": c.last_activity}
                for topic, c in agent.chats.items()
            ],
        }
        self._state_path.write_text(json.dumps(data))

    # ── 组装 ────────────────────────────────────────────────────────────

    def _new_topic(self):
        """「换个话题」切段的回调；没有持久对话记录的通道不需要。"""
        return None

    def _memory(self):
        """对话记忆。基类用进程内的；真正托管 Agent 的 `WebSession` 换成记在数据库里的（重启不丢）。"""
        return ListMemory()

    def _planner(self):
        if self.planner_override is not None:
            return self.planner_override
        account_id = self.config.account_id

        def plan(messages, commands):
            with SessionFactory() as db:
                bind_account(db, account_id)
                connection_id = default_ai_profile_id(db, account_id=account_id)
                if connection_id is None:
                    raise PlannerError(NO_AI_PROFILE_ERROR)
                provider, model, base_url, api_key = resolve_ai_profile(db, connection_id)
            return plan_command(
                messages, commands, provider=provider, model=model, api_key=api_key, base_url=base_url,
                transport=self.ai_transport, resolve=self.ai_resolve,
            )

        return plan

    def _summarizer(self):
        """对话压缩用的 AI：和规划器同一个默认 AI 连接。没配连接/调用失败由 Agent 退化成机械摘要。"""
        account_id = self.config.account_id

        def summarize(prior: str, text: str) -> str:
            with SessionFactory() as db:
                bind_account(db, account_id)
                connection_id = default_ai_profile_id(db, account_id=account_id)
                if connection_id is None:
                    raise PlannerError(NO_AI_PROFILE_ERROR)
                provider, model, base_url, api_key = resolve_ai_profile(db, connection_id)
            return summarize_dialogue(
                prior, text, provider=provider, model=model, api_key=api_key, base_url=base_url,
                transport=self.ai_transport, resolve=self.ai_resolve)

        return summarize

    def _make_agent(self, exe, channel: Channel, chats=None) -> Agent:
        """通道支持分房间（Telegram 开了话题的群）→ 每场聊文献自动开一个房间、聊完关掉；
        否则单通道聊天。"""
        rooms = channel.supports_rooms
        return Agent(
            exe=exe, planner=self._planner(), send=channel.send, max_text=channel.max_text,
            idle_minutes=self.config.idle_minutes, command_room=channel.command_room, chats=chats,
            open_room=channel.open_room if rooms else None,
            room_link=getattr(channel, "room_link", None) if rooms else None,
            close_room=channel.close_room if rooms else None,
            # 话题开在哪个目的地要记下来才删得掉；没有目的地概念的通道（桌面页）不记
            room_destination=getattr(channel, "room_destination", self.config.destination_id) if rooms else None,
            room_bound=getattr(channel, "bind_room", None) if rooms else None,
            memory=self._memory(), summarizer=self._summarizer(), new_topic=self._new_topic(),
        )

    def _handle(self, agent: Agent, channel: Channel, event: Event) -> None:
        if event.kind == "button":
            channel.ack_button(event, agent.on_callback(event.data, event.room))
        elif event.kind == "text":
            agent.on_text(event.text, event.room)


def run_supervisor(stop: threading.Event, *, api_base: str, **transports: Any) -> None:
    """周期性对账：开着命令机器人的账号起 Telegram 窗口线程，关掉/改了配置的停掉重起。
    （Agent 不在这里：它跑在 `web_runner.run_web_dispatcher`，对所有账号一视同仁。）"""
    from app.bot.telegram_surface import TelegramSurface  # noqa: PLC0415 — 它反过来 import 本模块的 state_dir

    running: dict[int, tuple[BotConfig, TelegramSurface, threading.Event]] = {}
    while not stop.is_set():
        try:
            with SessionFactory() as db:
                wanted = {c.account_id: c for c in load_active_configs(db)}
        except Exception:  # noqa: BLE001
            log.exception("读命令机器人配置失败")
            wanted = {aid: entry[0] for aid, entry in running.items()}
        for account_id in list(running):
            config, thread, own_stop = running[account_id]
            if account_id not in wanted or wanted[account_id] != config or not thread.is_alive():
                own_stop.set()
                del running[account_id]
        for account_id, config in wanted.items():
            if account_id not in running:
                own_stop = threading.Event()
                thread = TelegramSurface(config, stop=own_stop,
                                         telegram_transport=transports.get("telegram_transport"))
                thread.start()
                running[account_id] = (config, thread, own_stop)
        stop.wait(CONFIG_REFRESH_SECONDS)
    for _config, _thread, own_stop in running.values():
        own_stop.set()


__all__ = ["AccountBot", "ensure_api_token", "run_supervisor"]
