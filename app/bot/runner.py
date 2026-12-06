"""命令机器人的进程层：每个开了开关的账号一个线程，长轮询自己的命令频道。

`agent.py` 是纯逻辑、`channels/` 是各聊天平台的收发；这里负责「接真东西」的活：读账号配置/
解密 bot token、给 bot 自己要一个 API 令牌、按目的地类型造通道、落轮询游标和聊天模式
（重启不重放已处理的消息、聊到一半重启不丢通道）、把通道的事件喂给 Agent。

白名单（只认配置的那个频道）在通道里做，见 `channels/telegram.py`。
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

from app.bot.agent import Agent, ChatMode
from app.bot.channels import Channel, ChannelError, Event, TelegramChannel
from app.bot.config import BotConfig, load_active_configs
from app.bot.exe_client import ExeClient
from domain.accounts import create_api_token, list_api_tokens, revoke_api_token
from features.ai_enrichment import NO_AI_PROFILE_ERROR, default_ai_profile_id, resolve_ai_profile
from features.chat_delivery import destination_credentials
from features.command_planner import PlannerError, plan_command
from infra.config import settings
from infra.db import SessionFactory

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
        for old in list_api_tokens(db, account_id):
            if old.name == TOKEN_NAME and not old.revoked:
                revoke_api_token(db, old.id, account_id=account_id)
        _dto, plaintext = create_api_token(db, account_id, name=TOKEN_NAME)
        db.commit()
    path.write_text(plaintext)
    path.chmod(0o600)
    return plaintext


class AccountBot(threading.Thread):
    #: 状态文件名前缀：Telegram 与桌面页（`web_runner.py` 的子类）各自一份，互不覆盖
    STATE_PREFIX = "state"

    def __init__(
        self, config: BotConfig, *, api_base: str, stop: threading.Event,
        telegram_transport=None, exe_transport=None, ai_transport=None, ai_resolve=None, planner=None,
    ) -> None:
        super().__init__(name=f"bot-{config.account_id}", daemon=True)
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

    def _planner(self):
        if self.planner_override is not None:
            return self.planner_override
        account_id = self.config.account_id

        def plan(messages, commands):
            with SessionFactory() as db:
                connection_id = default_ai_profile_id(db, account_id=account_id)
                if connection_id is None:
                    raise PlannerError(NO_AI_PROFILE_ERROR)
                provider, model, base_url, api_key = resolve_ai_profile(db, connection_id)
            return plan_command(
                messages, commands, provider=provider, model=model, api_key=api_key, base_url=base_url,
                transport=self.ai_transport, resolve=self.ai_resolve,
            )

        return plan

    def _make_channel(self, destination, bot_token: str) -> Channel:
        """按目的地类型造通道。以后加平台就在这里分支（目前只有 Telegram）。"""
        return TelegramChannel(
            bot_token=bot_token, chat_id=str(destination.config.get("chat_id") or ""),
            command_room=destination.config.get("thread_id") or None, transport=self.tg_transport,
        )

    # ── 主循环 ──────────────────────────────────────────────────────────

    def run(self) -> None:
        cfg = self.config
        while not self.stop_event.is_set():
            try:
                with SessionFactory() as db:
                    destination, bot_token = destination_credentials(
                        db, account_id=cfg.account_id, destination_id=cfg.destination_id)
                channel = self._make_channel(destination, bot_token)
                token = ensure_api_token(cfg.account_id, self.api_base, transport=self.exe_transport)
                exe = ExeClient(self.api_base, token, transport=self.exe_transport)
                chats = self._load_state(channel)
                agent = self._make_agent(exe, channel, chats)
                log.info("账号 %s 的命令机器人开始收消息（%s）", cfg.account_id, channel.name)
                self._poll_forever(agent, channel)
                return
            except Exception:  # noqa: BLE001 — 配置/网络问题都不该让线程静默死掉
                log.exception("账号 %s 的命令机器人出错，稍后重试", cfg.account_id)
                self.stop_event.wait(ERROR_BACKOFF_SECONDS * 6)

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
        )

    def _poll_forever(self, agent: Agent, channel: Channel) -> None:
        while not self.stop_event.is_set():
            try:
                events = channel.poll(busy=agent.busy())
            except ChannelError as exc:
                log.warning("%s", exc)
                self.stop_event.wait(ERROR_BACKOFF_SECONDS)
                continue
            for event in events:
                try:
                    self._handle(agent, channel, event)
                except Exception:  # noqa: BLE001
                    log.exception("处理事件出错")
                    agent.say("⚠️ 内部出错了，已记日志。")
            if events or not self.stop_event.is_set():
                self._save_state(agent, channel)
            try:
                agent.tick()
            except Exception:  # noqa: BLE001
                log.exception("tick 出错")

    def _handle(self, agent: Agent, channel: Channel, event: Event) -> None:
        if event.kind == "button":
            channel.ack_button(event, agent.on_callback(event.data, event.room))
        elif event.kind == "text":
            agent.on_text(event.text, event.room)


def run_supervisor(
    stop: threading.Event, *, api_base: str, **transports: Any,
) -> None:
    """周期性对账：开关开着的账号起线程，关掉/改了配置的停线程重起。"""
    running: dict[int, tuple[BotConfig, AccountBot, threading.Event]] = {}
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
                thread = AccountBot(config, api_base=api_base, stop=own_stop, **transports)
                thread.start()
                running[account_id] = (config, thread, own_stop)
        stop.wait(CONFIG_REFRESH_SECONDS)
    for _config, _thread, own_stop in running.values():
        own_stop.set()


__all__ = ["AccountBot", "ensure_api_token", "run_supervisor"]
