"""在另一个群里重建这套话题（换机器人 / 换群的时候用）。

场景：推送话题、命令话题、每个研究意图各一个专属话题，原来都在群 A（机器人 A）里；现在要换到群 B（机器人 B）。
手工要建十几个话题、再建十几条目的地、再逐个把意向的话题记下来——这里一次做完。

规则：
  - **源 = 群 A 里带话题 id 的 Telegram 目的地**（推送话题、命令话题）。群里没有话题的（General、私聊）不复制：
    目标那条目的地本身就是群 B 的 General。
  - 每个源目的地在群 B 里建一个同名话题（名字预览时可改），再建一条目的地（用群 B 那条目的地的机器人），
    用途和源一样；推送类的，再把源目的地下每个意向的专属话题也在群 B 里建一遍。
  - **默认不改你现在选中的**（默认推送、命令频道）；`switch=True` 才把「源是默认/命令频道的」换成新的。
  - 可重复运行：已经复制过的（新目的地的 `mirrored_from` 指着源）跳过，不会建重复的话题。
  - 话题有创建频率限制，每建一个停 1 秒多；连续失败 3 次就停下，已建好的保留，再点一次接着做。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from app.bot.config import get_bot_settings, save_bot_settings
from app.shell.push_routing import topic_for
from domain.connections import get_connection, update_connection
from domain.intents import list_intents
from domain.rooms import KIND_INTENT, list_rooms
from features.chat_delivery import (
    PURPOSE_COMMAND,
    PURPOSE_PUSH,
    TelegramError,
    add_telegram_destination,
    create_topic_for_destination,
    destination_credentials,
    destination_purposes,
    list_telegram_destinations,
    set_default_telegram_destination,
)

MAX_ITEMS = 40
GIVE_UP_AFTER = 3
PAUSE_SECONDS = 1.1


class MirrorError(Exception):
    """复制不了的原因，给人看。"""


@dataclass(frozen=True)
class MirrorItem:
    source_id: int
    source_name: str
    title: str                  # 在新群里建的话题名（预览里可改）
    purposes: tuple[str, ...]
    is_default: bool
    is_command: bool
    intent_topics: int          # 这条源目的地下有几个意向的专属话题
    done: bool                  # 已经复制到这个目标群了


@dataclass
class MirrorResult:
    created: list[str] = field(default_factory=list)
    skipped: int = 0
    intent_topics: int = 0
    failed: list[str] = field(default_factory=list)
    switched: list[str] = field(default_factory=list)


def clean_title(name: str) -> str:
    """目的地名字 → 话题名：去掉「命令话题 」前缀和括号里的备注（（从 v1 迁移）、（新群）…）。"""
    text = re.sub(r"[（(][^）)]*[）)]", "", name or "").strip()
    text = re.sub(r"^命令话题\s*", "", text).strip()
    return text or "话题"


def _chat(row) -> str:
    return str(row.config.get("chat_id") or "").strip()


def source_chats(db, account_id: int, target_chat: str) -> list[tuple[str, int]]:
    """可以当「源」的群：有话题目的地、且不是目标群的那些（群 id 形如 -100…）。返回 [(群 id, 话题目的地数)]。"""
    counts: dict[str, int] = {}
    for row in list_telegram_destinations(db, account_id):
        chat = _chat(row)
        if chat and chat != target_chat and chat.startswith("-") and row.config.get("thread_id"):
            counts[chat] = counts.get(chat, 0) + 1
    return sorted(counts.items())


def _already(db, account_id: int, source_id: int, target_chat: str) -> bool:
    return any(
        row.config.get("mirrored_from") == source_id and _chat(row) == target_chat
        for row in list_telegram_destinations(db, account_id))


def plan_mirror(db, account_id: int, *, source_chat: str, target_destination_id: int) -> list[MirrorItem]:
    target, _token = destination_credentials(db, account_id=account_id, destination_id=target_destination_id)
    target_chat = _chat(target)
    if not target_chat or source_chat == target_chat:
        raise MirrorError("源群和目标群不能是同一个")
    command_id = get_bot_settings(db, account_id).destination_id
    items = []
    for row in list_telegram_destinations(db, account_id):
        if _chat(row) != source_chat or not row.config.get("thread_id") or row.id == target.id:
            continue
        if row.config.get("mirrored_from") is not None:
            continue                                  # 是以前复制出来的，不当源
        rooms = [r for r in list_rooms(db, account_id, owner_kind=KIND_INTENT) if r.destination_id == row.id]
        items.append(MirrorItem(
            row.id, row.name, clean_title(row.name), destination_purposes(row), bool(row.is_default),
            row.id == command_id, len(rooms), _already(db, account_id, row.id, target_chat)))
    if len(items) > MAX_ITEMS:
        raise MirrorError(f"这个群里有 {len(items)} 个话题目的地，超过一次最多 {MAX_ITEMS} 个")
    return items


def run_mirror(
    db, account_id: int, *, source_chat: str, target_destination_id: int, titles: dict[int, str] | None = None,
    switch: bool = False, transport=None, sleep: Callable[[float], None] = time.sleep,
) -> MirrorResult:
    titles = titles or {}
    target, token = destination_credentials(db, account_id=account_id, destination_id=target_destination_id)
    target_chat = _chat(target)
    items = plan_mirror(db, account_id, source_chat=source_chat, target_destination_id=target_destination_id)
    group_label = target.name
    result = MirrorResult()
    made: dict[int, int] = {}                          # 源目的地 id → 新目的地 id（这次新建的和以前建的）
    in_a_row = 0
    for item in items:
        if item.done:
            result.skipped += 1
            for row in list_telegram_destinations(db, account_id):
                if row.config.get("mirrored_from") == item.source_id and _chat(row) == target_chat:
                    made[item.source_id] = row.id
            continue
        title = (titles.get(item.source_id) or item.title).strip() or item.title
        try:
            thread_id = create_topic_for_destination(
                db, account_id=account_id, destination_id=target.id, name=title, transport=transport)
        except TelegramError as exc:
            result.failed.append(f"{title}：{exc}")
            in_a_row += 1
            if in_a_row >= GIVE_UP_AFTER:
                break
            continue
        in_a_row = 0
        new = add_telegram_destination(
            db, account_id=account_id, name=f"{title}（{group_label}）", chat_id=target_chat, thread_id=thread_id,
            bot_token=token, purposes=list(item.purposes))
        update_connection(db, new.id, config={**new.config, "mirrored_from": item.source_id})
        db.commit()
        made[item.source_id] = new.id
        result.created.append(title)
        sleep(PAUSE_SECONDS)
    # 推送类的：把它下面每个意向的专属话题也在新群里建出来
    intents = {i.id: i for i in list_intents(db, account_id=account_id)}
    for item in items:
        new_id = made.get(item.source_id)
        if new_id is None or PURPOSE_PUSH not in item.purposes:
            continue
        destination = get_connection(db, new_id)
        for room in list_rooms(db, account_id, owner_kind=KIND_INTENT):
            if room.destination_id != item.source_id or room.owner_id not in intents:
                continue
            thread_id, _note = topic_for(
                db, account_id=account_id, intent=intents[room.owner_id], destination=destination, transport=transport)
            db.commit()
            if thread_id:
                result.intent_topics += 1
                sleep(PAUSE_SECONDS)
    if switch:
        current = get_bot_settings(db, account_id)
        for item in items:
            new_id = made.get(item.source_id)
            if new_id is None:
                continue
            if item.is_default:
                set_default_telegram_destination(db, account_id=account_id, destination_id=new_id)
                result.switched.append("默认推送")
            if item.is_command and PURPOSE_COMMAND in item.purposes:
                save_bot_settings(db, account_id, enabled=current.enabled, destination_id=new_id,
                                  idle_minutes=current.idle_minutes)
                result.switched.append("命令频道")
        db.commit()
    return result
