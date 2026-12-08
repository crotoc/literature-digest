"""推送路由：一条推送消息该发给哪些目的地、在目的地里用哪个话题——并真的发出去。

跨 domain/feature 的组合（`domain/intents` 的路由表 + `features/chat_delivery` 的发送），所以放
`app/shell/`，worker 和 exe 共用。设计与取舍见 Obsidian `refs/telegram-routing-design.md`。

解析规则：
1. 目的地集合 = 该意图选过的、**此刻能推送**的；没选过 → 各 kind 的默认推送目的地。
2. 选过但全都不可用（被停用/删了）→ 回落默认，并在结果里注明。
3. 扇出：每个目的地各发一份，互不影响；每个的成败都回报，不静默丢。
4. Telegram 话题：该 (意图×目的地) 已建过就用；没建过就**懒创建**；建不了就退回目的地自己配的话题。
   Telegram 明确拒绝（不是话题群/没权限）会记成 `thread_id=0`，之后不再重试（`mktopic` 可强制重建）；
   纯网络故障不记，下次再试。
5. 同一个 (目的地, 话题) 只发一次。
"""

from __future__ import annotations

from dataclasses import dataclass

from domain.intents import (
    IntentDTO,
    list_intent_destination_ids,
)
from domain.rooms import KIND_INTENT, UNAVAILABLE, get_room, set_room
from features.chat_delivery import (
    TELEGRAM_CONNECTION_KIND,
    AppriseError,
    TelegramError,
    TelegramNotConfigured,
    create_topic_for_destination,
    default_push_destinations,
    list_push_targets,
    send_to_destination,
)


@dataclass(frozen=True)
class PushResult:
    destination: str      # 目的地名字
    ok: bool
    detail: str = ""      # 失败原因，或「话题已新建/建话题失败已退回…」这类备注


def resolve_destinations(db, *, account_id: int, intent_id: int):
    """返回 `(目的地列表, 备注)`。备注非空 = 发生了回落。"""
    chosen_ids = list_intent_destination_ids(db, intent_id)
    targets = {row.id: row for row in list_push_targets(db, account_id)}
    chosen = [targets[i] for i in chosen_ids if i in targets]
    if chosen:
        return chosen, ""
    note = "指定的目的地都不可用，已发到默认" if chosen_ids else ""
    return default_push_destinations(db, account_id), note


def topic_for(
    db, *, account_id: int, intent: IntentDTO, destination, transport=None,
) -> tuple[int | None, str]:
    """(话题 id 或 None, 备注)。只有 Telegram 有话题。"""
    if destination.kind != TELEGRAM_CONNECTION_KIND:
        return None, ""
    cached = get_room(db, account_id, KIND_INTENT, intent.id, destination.id)
    if cached:
        return cached, ""
    if cached == UNAVAILABLE:
        return None, ""            # 之前被明确拒绝过，不重试风暴
    try:
        thread_id = create_topic_for_destination(
            db, account_id=account_id, destination_id=destination.id, name=intent.name, transport=transport)
    except TelegramError as exc:
        if not str(exc).startswith("连接"):       # 网络抖动不记；Telegram 明确拒绝才记
            set_room(db, account_id, KIND_INTENT, intent.id, destination.id, UNAVAILABLE)
        return None, f"没能建专属话题（{exc}），已发到目的地默认话题"
    except TelegramNotConfigured as exc:
        return None, str(exc)
    set_room(db, account_id, KIND_INTENT, intent.id, destination.id, thread_id)
    return thread_id, "已新建专属话题"


def route_push(
    db, *, account_id: int, intent: IntentDTO, text: str, html: bool = True,
    transport=None, notify=None,
) -> list[PushResult]:
    destinations, note = resolve_destinations(db, account_id=account_id, intent_id=intent.id)
    if not destinations:
        return [PushResult("（无）", False, "没有可用的推送目的地——去设置页配一个")]
    results: list[PushResult] = []
    seen: set[tuple] = set()
    for destination in destinations:
        thread_id, topic_note = topic_for(
            db, account_id=account_id, intent=intent, destination=destination, transport=transport)
        db.commit()  # §12.2：话题记录先落盘，发消息（联网）时不持有写事务
        key = (destination.kind, destination.config.get("chat_id") or destination.id,
               thread_id if thread_id is not None else destination.config.get("thread_id"))
        if key in seen:
            continue
        seen.add(key)
        notes = "；".join(x for x in (note, topic_note) if x)
        try:
            send_to_destination(
                db, account_id=account_id, destination_id=destination.id, text=text, html=html,
                thread_id=thread_id, transport=transport, notify=notify)
            results.append(PushResult(destination.name, True, notes))
        except (TelegramError, AppriseError, TelegramNotConfigured) as exc:
            results.append(PushResult(destination.name, False, str(exc)))
    db.commit()
    return results
