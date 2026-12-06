"""domain/rooms 的对外表面。外部只许 import 这里的东西，不碰 models.py。"""

from domain.rooms.service import (
    KIND_CHAT,
    KIND_INTENT,
    KINDS,
    UNAVAILABLE,
    RoomDTO,
    forget_destination,
    forget_room,
    get_room,
    list_rooms,
    set_room,
)

__all__ = [
    "KINDS",
    "KIND_CHAT",
    "KIND_INTENT",
    "UNAVAILABLE",
    "RoomDTO",
    "forget_destination",
    "forget_room",
    "get_room",
    "list_rooms",
    "set_room",
]
