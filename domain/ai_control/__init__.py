"""domain/ai_control：桌面「AI 控制」页和命令机器人之间的收发箱。详见 contract.py。"""

from domain.ai_control.contract import (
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
