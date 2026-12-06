"""domain/rooms 的业务逻辑。和别的 domain 一样：收调用方的 `Session`，不 commit。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from domain.rooms.models import Room

KIND_INTENT = "intent"
KIND_CHAT = "chat"
KINDS = (KIND_INTENT, KIND_CHAT)
#: `room_id` 的哨兵：试过开，平台明确拒绝
UNAVAILABLE = 0


@dataclass(frozen=True)
class RoomDTO:
    id: int
    account_id: int
    owner_kind: str
    owner_id: int
    destination_id: int
    room_id: int
    created_at: datetime


def _dto(row: Room) -> RoomDTO:
    return RoomDTO(row.id, row.account_id, row.owner_kind, row.owner_id,
                   row.destination_id, row.room_id, row.created_at)


def _find(db: Session, account_id: int, owner_kind: str, owner_id: int, destination_id: int) -> Room | None:
    return db.scalar(select(Room).where(
        Room.account_id == account_id, Room.owner_kind == owner_kind,
        Room.owner_id == owner_id, Room.destination_id == destination_id))


def get_room(db: Session, account_id: int, owner_kind: str, owner_id: int, destination_id: int) -> int | None:
    """平台房间 id；没记过 = None；记过「被拒」= 0。"""
    row = _find(db, account_id, owner_kind, owner_id, destination_id)
    return row.room_id if row else None


def set_room(
    db: Session, account_id: int, owner_kind: str, owner_id: int, destination_id: int, room_id: int,
) -> RoomDTO:
    row = _find(db, account_id, owner_kind, owner_id, destination_id)
    if row is None:
        row = Room(account_id=account_id, owner_kind=owner_kind, owner_id=owner_id,
                   destination_id=destination_id, room_id=room_id)
        db.add(row)
    else:
        row.room_id = room_id
    db.flush()
    return _dto(row)


def list_rooms(
    db: Session, account_id: int, *, owner_kind: str | None = None, owner_id: int | None = None,
    real_only: bool = True,
) -> list[RoomDTO]:
    """这个账号的房间，新的在前。`real_only`：不含「被拒」那种占位行（它们不对应任何真房间）。"""
    query = select(Room).where(Room.account_id == account_id)
    if owner_kind is not None:
        query = query.where(Room.owner_kind == owner_kind)
    if owner_id is not None:
        query = query.where(Room.owner_id == owner_id)
    if real_only:
        query = query.where(Room.room_id != UNAVAILABLE)
    return [_dto(r) for r in db.scalars(query.order_by(Room.id.desc()))]


def forget_room(db: Session, room_pk: int, *, account_id: int) -> None:
    """只删这行记录（平台那边的房间要先删掉）。不存在/不是这个账号的 = 什么也不做。"""
    row = db.get(Room, room_pk)
    if row is not None and row.account_id == account_id:
        db.delete(row)
        db.flush()


def forget_destination(db: Session, account_id: int, destination_id: int) -> None:
    """某条目的地被删了：它的房间记录一并清掉（群都没了，也就没法再删话题）。"""
    for row in db.scalars(select(Room).where(
            Room.account_id == account_id, Room.destination_id == destination_id)):
        db.delete(row)
    db.flush()
