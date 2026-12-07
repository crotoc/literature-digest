"""命令机器人的配置：存在**账号级设置**里（`domain/settings`，module=`telegram_bot`），
设置页读写，bot 进程读。三个键：

| key | 值 | 含义 |
|---|---|---|
| `enabled` | bool | 总开关；关了 bot 对这个账号什么都不处理 |
| `destination_id` | int | 命令频道 = 哪一条 `telegram_destination` 连接（复用已有 bot 和 chat_id） |
| `idle_minutes` | int | 聊天通道空闲多久自动关闭，默认 30 |
"""

from __future__ import annotations

from dataclasses import dataclass

from app.shell.tenant import scan_accounts
from domain.settings import (
    delete_account_setting,
    get_account_setting,
    list_account_ids_with_setting,
    set_account_setting,
)
from infra.db import bind_account

MODULE = "telegram_bot"
DEFAULT_IDLE_MINUTES = 30
MIN_IDLE_MINUTES = 1
MAX_IDLE_MINUTES = 24 * 60


@dataclass(frozen=True)
class BotConfig:
    account_id: int
    destination_id: int
    idle_minutes: int = DEFAULT_IDLE_MINUTES


@dataclass(frozen=True)
class BotSettings:
    """设置页要展示的完整状态（含没开的）。"""

    enabled: bool
    destination_id: int | None
    idle_minutes: int


def _clamp_idle(value) -> int:
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return DEFAULT_IDLE_MINUTES
    return max(MIN_IDLE_MINUTES, min(MAX_IDLE_MINUTES, minutes))


def get_bot_settings(db, account_id: int) -> BotSettings:
    enabled = get_account_setting(db, account_id=account_id, module=MODULE, key="enabled") is True
    destination_id = get_account_setting(db, account_id=account_id, module=MODULE, key="destination_id")
    idle = get_account_setting(db, account_id=account_id, module=MODULE, key="idle_minutes")
    return BotSettings(
        enabled=enabled,
        destination_id=destination_id if isinstance(destination_id, int) else None,
        idle_minutes=_clamp_idle(idle) if idle is not None else DEFAULT_IDLE_MINUTES,
    )


def save_bot_settings(
    db, account_id: int, *, enabled: bool, destination_id: int | None, idle_minutes: int
) -> BotSettings:
    set_account_setting(db, account_id=account_id, module=MODULE, key="enabled", value=bool(enabled))
    if destination_id is not None:
        set_account_setting(db, account_id=account_id, module=MODULE, key="destination_id",
                            value=int(destination_id))
    set_account_setting(db, account_id=account_id, module=MODULE, key="idle_minutes",
                        value=_clamp_idle(idle_minutes))
    return get_bot_settings(db, account_id)


def forget_destination(db, account_id: int, destination_id: int) -> bool:
    """命令频道指向的目的地被删了：清掉选择并关掉开关（否则 bot 会反复读一条不存在的目的地）。
    返回有没有动过。"""
    current = get_bot_settings(db, account_id)
    if current.destination_id != destination_id:
        return False
    delete_account_setting(db, account_id=account_id, module=MODULE, key="destination_id")
    set_account_setting(db, account_id=account_id, module=MODULE, key="enabled", value=False)
    return True


def load_active_configs(db) -> list[BotConfig]:
    """此刻应该有 bot 在跑的账号：开关开着且选了命令频道。"""
    out = []
    for account_id in scan_accounts(db, lambda s: list_account_ids_with_setting(s, module=MODULE, key="enabled")):
        bind_account(db, account_id)
        settings = get_bot_settings(db, account_id)
        if settings.enabled and settings.destination_id is not None:
            out.append(BotConfig(account_id, settings.destination_id, settings.idle_minutes))
    return out


@dataclass(frozen=True)
class MirrorTarget:
    """桌面对话要镜像到哪：哪条 Telegram 目的地、能不能给每场聊天开独立话题。"""

    destination_id: int
    rooms: bool            # 目的地配了话题 id = 开了话题的群，才能给每场聊天开话题


def mirror_target(db, account_id: int) -> MirrorTarget | None:
    """这个账号开着 Telegram 命令机器人吗？开着就返回镜像去向，否则 None（只用桌面）。"""
    settings = get_bot_settings(db, account_id)
    if not settings.enabled or settings.destination_id is None:
        return None
    from features.chat_delivery import list_destinations  # noqa: PLC0415 — 配置模块保持轻量

    for destination in list_destinations(db, account_id=account_id):
        if destination.id == settings.destination_id:
            return MirrorTarget(destination.id, bool(destination.config.get("thread_id")))
    return None
