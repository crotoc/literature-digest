"""domain/ai_control 的对外表面。外部只许 import 这里的东西，不碰 models.py。"""

from domain.ai_control.service import (
    MAX_TEXT_CHARS,
    MessageDTO,
    RoomDTO,
    RoomNotFound,
    accounts_with_pending,
    claim_pending,
    close_room,
    delete_room,
    list_messages,
    list_rooms,
    open_room,
    post_agent_message,
    post_user_button,
    post_user_text,
)

__all__ = [
    "MAX_TEXT_CHARS",
    "MessageDTO",
    "RoomDTO",
    "RoomNotFound",
    "accounts_with_pending",
    "claim_pending",
    "close_room",
    "delete_room",
    "list_messages",
    "list_rooms",
    "open_room",
    "post_agent_message",
    "post_user_button",
    "post_user_text",
]
