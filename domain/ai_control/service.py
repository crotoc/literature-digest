"""domain/ai_control 的业务逻辑。和别的 domain 一样：收调用方的 `Session`，不 commit。

每个函数都带 `account_id` 核对归属：一个账号看不到、也写不进别人的会话。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from domain.ai_control.models import AiControlMessage, AiControlRoom

MAX_TEXT_CHARS = 8000


class RoomNotFound(Exception):
    """这个会话不存在，或不属于这个账号。"""


@dataclass(frozen=True)
class RoomDTO:
    id: int
    title: str
    status: str
    created_at: datetime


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


def _room_dto(row: AiControlRoom) -> RoomDTO:
    return RoomDTO(row.id, row.title, row.status, row.created_at)


def _message_dto(row: AiControlMessage) -> MessageDTO:
    buttons = None
    if row.buttons:
        buttons = [[(label, data) for label, data in line] for line in json.loads(row.buttons)]
    return MessageDTO(row.id, row.room_id, row.direction, row.kind, row.body, buttons,
                      row.buttons_used, row.created_at)


def _own_room(db: Session, account_id: int, room_id: int | None) -> None:
    if room_id is None:
        return
    row = db.get(AiControlRoom, room_id)
    if row is None or row.account_id != account_id:
        raise RoomNotFound(f"会话不存在：{room_id}")


# ── 会话 ────────────────────────────────────────────────────────────────

def open_room(db: Session, *, account_id: int, title: str) -> RoomDTO:
    row = AiControlRoom(account_id=account_id, title=(title or "新会话").strip()[:200] or "新会话")
    db.add(row)
    db.flush()
    return _room_dto(row)


def close_room(db: Session, *, account_id: int, room_id: int) -> None:
    _own_room(db, account_id, room_id)
    db.get(AiControlRoom, room_id).status = "closed"
    db.flush()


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

def _add(db, *, account_id, room_id, direction, kind, body, buttons=None) -> AiControlMessage:
    _own_room(db, account_id, room_id)
    row = AiControlMessage(
        account_id=account_id, room_id=room_id, direction=direction, kind=kind,
        body=body, buttons=json.dumps(buttons, ensure_ascii=False) if buttons else None,
        handled=direction == "out",
    )
    db.add(row)
    db.flush()
    return row


def post_user_text(db: Session, *, account_id: int, room_id: int | None, text: str) -> MessageDTO:
    text = (text or "").strip()
    if not text:
        raise ValueError("消息不能为空")
    return _message_dto(_add(db, account_id=account_id, room_id=room_id, direction="in",
                             kind="text", body=text[:MAX_TEXT_CHARS]))


def post_user_button(
    db: Session, *, account_id: int, room_id: int | None, data: str, message_id: int,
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
                             kind="button", body=data))


def post_agent_message(
    db: Session, *, account_id: int, room_id: int | None, text: str,
    buttons: list[list[tuple[str, str]]] | None = None,
) -> MessageDTO:
    return _message_dto(_add(db, account_id=account_id, room_id=room_id, direction="out",
                             kind="text", body=text, buttons=buttons))


def list_messages(
    db: Session, *, account_id: int, room_id: int | None, after_id: int = 0, limit: int = 200,
) -> list[MessageDTO]:
    """某个会话里 id 大于 `after_id` 的消息（用户的和机器人的），按时间正序。"""
    _own_room(db, account_id, room_id)
    stmt = select(AiControlMessage).where(
        AiControlMessage.account_id == account_id, AiControlMessage.id > after_id,
        AiControlMessage.room_id.is_(None) if room_id is None else AiControlMessage.room_id == room_id,
    ).order_by(AiControlMessage.id).limit(limit)
    return [_message_dto(r) for r in db.scalars(stmt)]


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
