"""domain/ai_control 的业务逻辑。和别的 domain 一样：收调用方的 `Session`，不 commit。

每个函数都带 `account_id` 核对归属：一个账号看不到、也写不进别人的会话。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from domain.ai_control.models import AiControlMessage, AiControlRoom

MAX_TEXT_CHARS = 8000


_HIDDEN_KINDS = ("note", "break")


class RoomNotFound(Exception):
    """这个会话不存在，或不属于这个账号。"""


@dataclass(frozen=True)
class RoomDTO:
    id: int
    title: str
    status: str
    created_at: datetime
    telegram_state: str = "off"
    telegram_thread_id: int | None = None
    telegram_destination_id: int | None = None
    chat_thread_id: int | None = None


@dataclass(frozen=True)
class MessageDTO:
    id: int
    room_id: int | None
    direction: str
    kind: str
    body: str
    buttons: list[list[tuple[str, str]]] | None
    buttons_used: bool
    created_at: datetime
    origin: str = "agent"
    tg_message_id: int | None = None


@dataclass(frozen=True)
class MirrorItem:
    """镜像线程要发到 Telegram 的一条消息，连同它所在会话的 Telegram 去向。"""

    message: MessageDTO
    room_state: str            # 命令栏恒为 "linked"
    room_thread_id: int | None


def _room_dto(row: AiControlRoom) -> RoomDTO:
    return RoomDTO(row.id, row.title, row.status, row.created_at, row.telegram_state,
                   row.telegram_thread_id, row.telegram_destination_id, row.chat_thread_id)


def _message_dto(row: AiControlMessage) -> MessageDTO:
    buttons = None
    if row.buttons:
        buttons = [[(label, data) for label, data in line] for line in json.loads(row.buttons)]
    return MessageDTO(row.id, row.room_id, row.direction, row.kind, row.body, buttons,
                      row.buttons_used, row.created_at, row.origin, row.tg_message_id)


def _own_room(db: Session, account_id: int, room_id: int | None) -> None:
    if room_id is None:
        return
    row = db.get(AiControlRoom, room_id)
    if row is None or row.account_id != account_id:
        raise RoomNotFound(f"会话不存在：{room_id}")


# ── 会话 ────────────────────────────────────────────────────────────────

def open_room(db: Session, *, account_id: int, title: str, mirror: bool = False) -> RoomDTO:
    """`mirror=True`：这个账号开着 Telegram，会话要在那边也开一个话题（镜像线程去建）。"""
    row = AiControlRoom(account_id=account_id, title=(title or "新会话").strip()[:200] or "新会话",
                        telegram_state="pending" if mirror else "off")
    db.add(row)
    db.flush()
    return _room_dto(row)


def get_room(db: Session, *, account_id: int, room_id: int) -> RoomDTO:
    _own_room(db, account_id, room_id)
    return _room_dto(db.get(AiControlRoom, room_id))


def find_open_room_for_chat(db: Session, *, account_id: int, chat_thread_id: int) -> RoomDTO | None:
    """这个「聊文献」会话已经在 AI 控制/Telegram 里开着一场了吗（转过去的幂等判断）。"""
    row = db.scalars(select(AiControlRoom).where(
        AiControlRoom.account_id == account_id, AiControlRoom.chat_thread_id == chat_thread_id,
        AiControlRoom.status == "open").order_by(AiControlRoom.id.desc())).first()
    return _room_dto(row) if row else None


def find_room_for_chat(db: Session, *, account_id: int, chat_thread_id: int) -> RoomDTO | None:
    """这个「聊文献」会话对应的 AI 控制会话（开着的或已收口的，取最新一个）。文献库面板、
    AI 控制、Telegram 三处看的是同一段聊天，靠这个对上号。"""
    row = db.scalars(select(AiControlRoom).where(
        AiControlRoom.account_id == account_id, AiControlRoom.chat_thread_id == chat_thread_id,
    ).order_by(AiControlRoom.id.desc())).first()
    return _room_dto(row) if row else None


def reopen_room(db: Session, *, account_id: int, room_id: int) -> None:
    _own_room(db, account_id, room_id)
    db.get(AiControlRoom, room_id).status = "open"
    db.flush()


def rename_room(db: Session, *, account_id: int, room_id: int, title: str) -> None:
    _own_room(db, account_id, room_id)
    db.get(AiControlRoom, room_id).title = (title or "新会话").strip()[:200] or "新会话"
    db.flush()


def enable_telegram(db: Session, *, account_id: int, room_id: int) -> None:
    """让这场会话从现在起镜像到 Telegram（建话题；已有的历史不补发）。已经在镜像就什么也不做。"""
    _own_room(db, account_id, room_id)
    row = db.get(AiControlRoom, room_id)
    if row.telegram_state in ("off", "closed"):
        row.telegram_state = "pending"
        row.telegram_thread_id = None
        row.telegram_destination_id = None
        db.flush()


def post_synced(
    db: Session, *, account_id: int, room_id: int, role: str, text: str, mirror: bool,
) -> MessageDTO:
    """把文献库面板里发生的一句话记进会话：用户说的记成「已处理」的收件（机器人不会再去回答它），
    回答/系统提示记成机器人的话。镜像规则和别处一样由会话的 Telegram 状态决定。"""
    user = role == "user"
    return _message_dto(_add(
        db, account_id=account_id, room_id=room_id, direction="in" if user else "out", kind="text",
        body=text[:MAX_TEXT_CHARS], origin="web" if user else "agent", mirror=mirror, handled=True if user else None))


def bind_chat_thread(db: Session, *, account_id: int, room_id: int, chat_thread_id: int) -> None:
    """记下这场会话聊的是哪个「聊文献」会话；Telegram 话题要凭它登记进 `rooms` 表才删得掉。"""
    _own_room(db, account_id, room_id)
    db.get(AiControlRoom, room_id).chat_thread_id = chat_thread_id
    db.flush()


def close_room(db: Session, *, account_id: int, room_id: int) -> None:
    _own_room(db, account_id, room_id)
    db.get(AiControlRoom, room_id).status = "closed"
    db.flush()


def archive_room(db: Session, *, account_id: int, room_id: int) -> None:
    """用户在列表里「关闭」一个会话：只是从列表收起，记录原样保留，随时能重新打开（和删除不同）。
    它和机器人「聊完了」的 `closed` 分开记：前者是用户收起，后者是这场聊天已经结束。"""
    _own_room(db, account_id, room_id)
    db.get(AiControlRoom, room_id).status = "archived"
    db.flush()


def detach_telegram(db: Session, *, account_id: int, room_id: int) -> None:
    """这场会话不再对应任何 Telegram 话题（话题已删）：回到「不镜像」。再要镜像用 `enable_telegram`。"""
    _own_room(db, account_id, room_id)
    row = db.get(AiControlRoom, room_id)
    row.telegram_state, row.telegram_thread_id, row.telegram_destination_id = "off", None, None
    db.flush()


def search_rooms(db: Session, *, account_id: int, query: str, limit: int = 50) -> list[RoomDTO]:
    """按关键词找会话：标题或聊天内容里有就算（含已关闭的），最新的在前。"""
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    in_messages = select(AiControlMessage.room_id).where(
        AiControlMessage.account_id == account_id, AiControlMessage.room_id.is_not(None),
        AiControlMessage.kind.in_(("text", "summary")), AiControlMessage.body.ilike(pattern, escape="\\"))
    rows = db.scalars(select(AiControlRoom).where(
        AiControlRoom.account_id == account_id,
        or_(AiControlRoom.title.ilike(pattern, escape="\\"), AiControlRoom.id.in_(in_messages)),
    ).order_by(AiControlRoom.id.desc()).limit(limit)).all()
    return [_room_dto(r) for r in rows]


def list_rooms(db: Session, *, account_id: int) -> list[RoomDTO]:
    rows = db.scalars(select(AiControlRoom).where(AiControlRoom.account_id == account_id)
                      .order_by(AiControlRoom.id.desc())).all()
    return [_room_dto(r) for r in rows]


def delete_room(db: Session, *, account_id: int, room_id: int) -> None:
    """删掉一个会话和它的全部消息（不可撤销）。"""
    _own_room(db, account_id, room_id)
    db.execute(delete(AiControlMessage).where(AiControlMessage.room_id == room_id))
    db.delete(db.get(AiControlRoom, room_id))
    db.flush()


# ── 消息 ────────────────────────────────────────────────────────────────

def _add(
    db, *, account_id, room_id, direction, kind, body, buttons=None, origin="agent", mirror=False,
    handled=None,
) -> AiControlMessage:
    _own_room(db, account_id, room_id)
    # 要不要镜像到 Telegram：账号开着 Telegram，且这场会话没有被摘出镜像（`off`）。
    # 来自 Telegram 的消息天然已经显示在那边了。创建时就定下，免得以后才开 Telegram 时
    # 把全部历史当成「没发过」刷进去。
    if origin == "telegram":
        mirrored = True                     # 本来就是在 Telegram 里说的
    elif not mirror:
        mirrored = True                     # 账号没开 Telegram，没有可镜像的地方
    elif room_id is None:
        mirrored = False                    # 命令栏 → Telegram 的命令话题
    else:
        mirrored = db.get(AiControlRoom, room_id).telegram_state in ("off", "closed")   # 摘出镜像/话题已关的不发
    row = AiControlMessage(
        account_id=account_id, room_id=room_id, direction=direction, kind=kind,
        body=body, buttons=json.dumps(buttons, ensure_ascii=False) if buttons else None,
        handled=(direction == "out") if handled is None else handled, origin=origin, tg_sent=mirrored,
        tg_buttons_cleared=not (buttons and not mirrored),
    )
    db.add(row)
    db.flush()
    return row


def post_user_text(
    db: Session, *, account_id: int, room_id: int | None, text: str,
    origin: str = "web", mirror: bool = False,
) -> MessageDTO:
    text = (text or "").strip()
    if not text:
        raise ValueError("消息不能为空")
    return _message_dto(_add(db, account_id=account_id, room_id=room_id, direction="in", kind="text",
                             body=text[:MAX_TEXT_CHARS], origin=origin, mirror=mirror))


def post_user_button(
    db: Session, *, account_id: int, room_id: int | None, data: str, message_id: int,
    mirror: bool = False,
) -> MessageDTO:
    """用户点了某条消息上的按钮：记一条待处理事件，并把那条消息的按钮标成已用。"""
    source = db.get(AiControlMessage, message_id)
    if (source is None or source.account_id != account_id or source.direction != "out"
            or source.room_id != room_id or source.buttons_used):
        raise RoomNotFound("这个按钮已失效")
    allowed = {value for line in json.loads(source.buttons or "[]") for _label, value in line}
    if data not in allowed:
        raise RoomNotFound("这个按钮已失效")
    source.buttons_used = True
    db.flush()
    return _message_dto(_add(db, account_id=account_id, room_id=room_id, direction="in",
                             kind="button", body=data, origin="web", mirror=mirror))


def post_telegram_button(
    db: Session, *, account_id: int, tg_message_id: int, data: str,
) -> MessageDTO:
    """用户在 Telegram 里点了按钮：凭那条消息在 Telegram 的 id 找到原消息，校验、标记已用，
    记一条待处理事件。桌面那一侧因此看到按钮已用。找不到/已点过/数据不是它发出的 → `RoomNotFound`。"""
    source = db.scalars(select(AiControlMessage).where(
        AiControlMessage.account_id == account_id, AiControlMessage.direction == "out",
        AiControlMessage.tg_message_id == tg_message_id)).first()
    if source is None or source.buttons_used:
        raise RoomNotFound("这个按钮已失效")
    allowed = {value for line in json.loads(source.buttons or "[]") for _label, value in line}
    if data not in allowed:
        raise RoomNotFound("这个按钮已失效")
    source.buttons_used = True
    source.tg_buttons_cleared = True       # 点的就是 Telegram 这条，调用方自己摘按钮
    db.flush()
    return _message_dto(_add(db, account_id=account_id, room_id=source.room_id, direction="in",
                             kind="button", body=data, origin="telegram"))


def post_agent_message(
    db: Session, *, account_id: int, room_id: int | None, text: str,
    buttons: list[list[tuple[str, str]]] | None = None, mirror: bool = False,
) -> MessageDTO:
    return _message_dto(_add(db, account_id=account_id, room_id=room_id, direction="out",
                             kind="text", body=text, buttons=buttons, origin="agent", mirror=mirror))


def list_messages(
    db: Session, *, account_id: int, room_id: int | None, after_id: int = 0, limit: int = 200,
) -> list[MessageDTO]:
    """某个会话里 id 大于 `after_id` 的消息（用户的和机器人的），按时间正序。"""
    _own_room(db, account_id, room_id)
    stmt = select(AiControlMessage).where(
        AiControlMessage.account_id == account_id, AiControlMessage.id > after_id,
        AiControlMessage.kind.not_in(_HIDDEN_KINDS),         # 记忆条目、换话题标记不在界面上显示
        AiControlMessage.room_id.is_(None) if room_id is None else AiControlMessage.room_id == room_id,
    ).order_by(AiControlMessage.id).limit(limit)
    return [_message_dto(r) for r in db.scalars(stmt)]


def list_recent(
    db: Session, *, account_id: int, room_id: int | None, before_id: int | None = None, limit: int = 50,
) -> tuple[list[MessageDTO], bool]:
    """某个会话最近的一页消息（正序）和「更早还有没有」。`before_id` 给了就取比它更早的一页。
    打开页面只取最新一页，命令栏用几个月后也不会一次读全部历史。"""
    _own_room(db, account_id, room_id)
    stmt = select(AiControlMessage).where(
        AiControlMessage.account_id == account_id, AiControlMessage.kind.not_in(_HIDDEN_KINDS),
        AiControlMessage.room_id.is_(None) if room_id is None else AiControlMessage.room_id == room_id)
    if before_id is not None:
        stmt = stmt.where(AiControlMessage.id < before_id)
    rows = db.scalars(stmt.order_by(AiControlMessage.id.desc()).limit(limit + 1)).all()
    return [_message_dto(r) for r in reversed(rows[:limit])], len(rows) > limit


def latest_by_room(db: Session, *, account_id: int) -> dict[int | None, tuple[int, str]]:
    """每个会话最新一条对话消息的 `(id, direction)`，键是 room_id（None = 命令栏）。页面靠它发现看不见的
    会话里来了回复、哪些还在等回复。记忆条目、换话题标记、压缩摘要不算对话。"""
    newest = select(func.max(AiControlMessage.id)).where(
        AiControlMessage.account_id == account_id,
        AiControlMessage.kind.not_in((*_HIDDEN_KINDS, "summary")),
    ).group_by(AiControlMessage.room_id)
    rows = db.execute(select(AiControlMessage.room_id, AiControlMessage.id, AiControlMessage.direction)
                      .where(AiControlMessage.id.in_(newest)))
    return {room_id: (message_id, direction) for room_id, message_id, direction in rows}


# ── 机器人这一侧 ────────────────────────────────────────────────────────

def accounts_with_pending(db: Session) -> list[int]:
    """哪些账号有机器人还没取走的用户消息。"""
    return list(db.scalars(select(AiControlMessage.account_id).where(
        AiControlMessage.direction == "in", AiControlMessage.handled.is_(False)).distinct()))


def claim_pending(db: Session, *, account_id: int) -> list[MessageDTO]:
    """取走这个账号所有待处理的用户消息（按先后），并标成已取走。调用方要 commit。"""
    rows = db.scalars(select(AiControlMessage).where(
        AiControlMessage.account_id == account_id, AiControlMessage.direction == "in",
        AiControlMessage.handled.is_(False)).order_by(AiControlMessage.id)).all()
    for row in rows:
        row.handled = True
    db.flush()
    return [_message_dto(r) for r in rows]


# ── Telegram 镜像（桌面和 Telegram 是同一份对话的两个窗口）────────────────────

MAX_MIRROR_ATTEMPTS = 5


def list_unmirrored(db: Session, *, account_id: int, limit: int = 50) -> list[MirrorItem]:
    rows = db.scalars(select(AiControlMessage).where(
        AiControlMessage.account_id == account_id, AiControlMessage.tg_sent.is_(False))
        .order_by(AiControlMessage.id).limit(limit)).all()
    out = []
    for row in rows:
        if row.room_id is None:
            state, thread = "linked", None
        else:
            room = db.get(AiControlRoom, row.room_id)
            state, thread = room.telegram_state, room.telegram_thread_id
        out.append(MirrorItem(_message_dto(row), state, thread))
    return out


def mark_mirrored(db: Session, *, message_id: int, tg_message_id: int | None = None) -> None:
    row = db.get(AiControlMessage, message_id)
    row.tg_sent = True
    if tg_message_id is not None:
        row.tg_message_id = tg_message_id
    db.flush()


def note_mirror_failure(db: Session, *, message_id: int) -> bool:
    """镜像失败一次。超过 `MAX_MIRROR_ATTEMPTS` 就放弃（标成已镜像），免得一条永久失败的消息
    卡死后面所有消息；返回是否放弃了。"""
    row = db.get(AiControlMessage, message_id)
    row.tg_attempts += 1
    gave_up = row.tg_attempts >= MAX_MIRROR_ATTEMPTS
    if gave_up:
        row.tg_sent = True
    db.flush()
    return gave_up


def list_buttons_to_clear(db: Session, *, account_id: int) -> list[tuple[int, int]]:
    """桌面上已经点过、但 Telegram 那条消息上按钮还在的：(消息 id, Telegram 消息 id)。"""
    rows = db.scalars(select(AiControlMessage).where(
        AiControlMessage.account_id == account_id, AiControlMessage.buttons_used.is_(True),
        AiControlMessage.tg_buttons_cleared.is_(False), AiControlMessage.tg_message_id.is_not(None))).all()
    return [(r.id, r.tg_message_id) for r in rows]


def mark_buttons_cleared(db: Session, *, message_id: int) -> None:
    db.get(AiControlMessage, message_id).tg_buttons_cleared = True
    db.flush()


def rooms_pending_topic(db: Session, *, account_id: int) -> list[RoomDTO]:
    """等着在 Telegram 建话题的会话。要等 `chat_thread_id` 绑上才建（话题登记要用它）。"""
    rows = db.scalars(select(AiControlRoom).where(
        AiControlRoom.account_id == account_id, AiControlRoom.telegram_state == "pending",
        AiControlRoom.chat_thread_id.is_not(None)).order_by(AiControlRoom.id)).all()
    return [_room_dto(r) for r in rows]


def link_room(db: Session, *, account_id: int, room_id: int, thread_id: int, destination_id: int) -> None:
    _own_room(db, account_id, room_id)
    row = db.get(AiControlRoom, room_id)
    row.telegram_state, row.telegram_thread_id, row.telegram_destination_id = "linked", thread_id, destination_id
    db.flush()


def get_room_by_topic(db: Session, *, account_id: int, thread_id: int) -> RoomDTO | None:
    row = db.scalars(select(AiControlRoom).where(
        AiControlRoom.account_id == account_id, AiControlRoom.telegram_state == "linked",
        AiControlRoom.telegram_thread_id == thread_id)).first()
    return _room_dto(row) if row else None


def unlink_telegram(db: Session, *, account_id: int, thread_id: int) -> int:
    """Telegram 里的这个话题没了（被 `rooms-rm` 删了）：对应会话不再镜像，桌面上的记录保留。
    返回动了几个会话。"""
    rows = db.scalars(select(AiControlRoom).where(
        AiControlRoom.account_id == account_id, AiControlRoom.telegram_thread_id == thread_id)).all()
    for row in rows:
        row.telegram_state, row.telegram_thread_id = "off", None
    db.flush()
    return len(rows)


def rooms_to_close_topic(db: Session, *, account_id: int) -> list[RoomDTO]:
    """聊完了（桌面会话已结束）、话题还开着、且这场的消息都已镜像过去的会话——该去关话题了。"""
    rows = db.scalars(select(AiControlRoom).where(
        AiControlRoom.account_id == account_id, AiControlRoom.status.in_(("closed", "archived")),
        AiControlRoom.telegram_state == "linked")).all()
    out = []
    for row in rows:
        unsent = db.scalars(select(AiControlMessage.id).where(
            AiControlMessage.room_id == row.id, AiControlMessage.tg_sent.is_(False)).limit(1)).first()
        if unsent is None:
            out.append(_room_dto(row))
    return out


def mark_topic_closed(db: Session, *, account_id: int, room_id: int) -> None:
    _own_room(db, account_id, room_id)
    db.get(AiControlRoom, room_id).telegram_state = "closed"
    db.flush()


# ── 命令机器人的对话记忆（记在命令栏这一栏里，重启/闲置回收后不丢）─────────────────
#
# 记忆条目 `kind="note"`：一轮对话（用户的话 + 机器人这一轮做了什么的备忘），**不在界面上显示**；
# 压缩摘要 `kind="summary"`：早期对话被压成的一份摘要，**界面可见**（压缩不静默丢信息），`ref_id` 是
# 它覆盖到哪条记忆（含）。两者都标成「已镜像」，不会发到 Telegram。

def _memory_row(db: Session, *, account_id: int, kind: str, body: str, ref_id: int | None = None):
    row = AiControlMessage(
        account_id=account_id, room_id=None, direction="out", kind=kind, body=body, handled=True,
        origin="agent", tg_sent=True, tg_buttons_cleared=True, ref_id=ref_id)
    db.add(row)
    db.flush()
    return row


def post_memory_turn(db: Session, *, account_id: int, user_text: str, note: str) -> int:
    row = _memory_row(db, account_id=account_id, kind="note",
                      body=json.dumps({"user": user_text, "note": note}, ensure_ascii=False))
    return row.id


def post_memory_summary(db: Session, *, account_id: int, summary: str, covers_through: int) -> int:
    return _memory_row(db, account_id=account_id, kind="summary", body=summary, ref_id=covers_through).id


def load_memory(db: Session, *, account_id: int) -> tuple[str, list[tuple[int, str, str]]]:
    """(最新的压缩摘要, [(记忆 id, 用户的话, 备忘)])——只含摘要没覆盖到的记忆，按先后。"""
    base = select(AiControlMessage).where(AiControlMessage.account_id == account_id,
                                          AiControlMessage.room_id.is_(None))
    summary_row = db.scalars(base.where(AiControlMessage.kind == "summary")
                             .order_by(AiControlMessage.id.desc()).limit(1)).first()
    covered = (summary_row.ref_id or 0) if summary_row else 0
    rows = db.scalars(base.where(AiControlMessage.kind == "note", AiControlMessage.id > covered)
                      .order_by(AiControlMessage.id)).all()
    turns = []
    for row in rows:
        try:
            data = json.loads(row.body)
            turns.append((row.id, str(data.get("user", "")), str(data.get("note", ""))))
        except ValueError:
            continue
    return (summary_row.body if summary_row else ""), turns


def search_history(
    db: Session, *, account_id: int, query: str | None = None, room_id: int | None = None,
    all_rooms: bool = False, before_id: int | None = None, limit: int = 20,
) -> tuple[list[MessageDTO], int]:
    """查这个账号的对话记录（给机器人的 `history` 命令用）：用户说的、机器人回的、压缩摘要；
    不含按钮回调和记忆条目。按时间**倒序**（最新的在前），返回 (本页, 满足条件的总数)。"""
    stmt = select(AiControlMessage).where(
        AiControlMessage.account_id == account_id, AiControlMessage.kind.in_(("text", "summary")))
    if not all_rooms:
        stmt = stmt.where(AiControlMessage.room_id.is_(None) if room_id is None
                          else AiControlMessage.room_id == room_id)
    if query:
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(AiControlMessage.body.ilike(f"%{escaped}%", escape="\\"))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    if before_id is not None:
        stmt = stmt.where(AiControlMessage.id < before_id)
    rows = db.scalars(stmt.order_by(AiControlMessage.id.desc()).limit(limit)).all()
    return [_message_dto(r) for r in rows], total
