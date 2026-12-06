"""domain/rooms：目的地群里替意图、聊天开的房间（Telegram 话题等）记在哪。详见 contract.py。"""

from domain.rooms.contract import (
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
