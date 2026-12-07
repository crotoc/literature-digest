"""「聊文献」会话 ⇄ AI 控制会话：同一段聊天，三个窗口（文献库面板、AI 控制、Telegram）。

聊天内容只存在 `chat_threads` 里（唯一的历史）。AI 控制会话是它的窗口：文献库面板里每发一轮，
就把这一轮同步进对应的会话，所以在 AI 控制/Telegram 里能看到、能接着聊；反过来在 AI 控制里聊的，
本来就写进同一个聊天会话，面板里直接可见。改名、删除同理一处操作处处一致。
"""

from __future__ import annotations

from domain.ai_control import (
    RoomDTO,
    bind_chat_thread,
    delete_room,
    find_room_for_chat,
    list_rooms,
    open_room,
    post_synced,
    rename_room,
    reopen_room,
)
from domain.chat_threads import ChatMessageDTO, ChatThreadDTO, list_messages
from domain.rooms import KIND_CHAT, forget_room
from domain.rooms import list_rooms as list_platform_rooms
from features.chat_delivery import delete_topic_for_destination


def ensure_room(session, account_id: int, thread: ChatThreadDTO, title: str,
                earlier: list[ChatMessageDTO]) -> RoomDTO:
    """这个聊天会话对应的 AI 控制会话；没有就建（把已有的聊天记录搬进去，但不往 Telegram 发），
    已收口的重新打开（面板里又聊了，就是又活了）。"""
    room = find_room_for_chat(session, account_id=account_id, chat_thread_id=thread.id)
    if room is None:
        room = open_room(session, account_id=account_id, title=f"💬 {title}", mirror=False)
        bind_chat_thread(session, account_id=account_id, room_id=room.id, chat_thread_id=thread.id)
        for message in earlier:
            post_synced(session, account_id=account_id, room_id=room.id, role=message.role,
                        text=message.content, mirror=False)
    elif room.status != "open":
        reopen_room(session, account_id=account_id, room_id=room.id)
    return room


def sync_turn(session, account_id: int, thread: ChatThreadDTO, title: str, new: list[ChatMessageDTO]) -> None:
    """文献库面板里刚发的一轮：同步进对应会话（没有就建）。镜像规则由会话的 Telegram 状态决定。"""
    if not new:
        return
    new_ids = {m.id for m in new}
    earlier = [m for m in list_messages(session, thread.id) if m.id not in new_ids]
    room = ensure_room(session, account_id, thread, title, earlier)
    for message in new:
        post_synced(session, account_id=account_id, room_id=room.id, role=message.role,
                    text=message.content, mirror=True)


def rename_for_thread(session, account_id: int, thread_id: int, title: str) -> None:
    room = find_room_for_chat(session, account_id=account_id, chat_thread_id=thread_id)
    if room is not None:
        rename_room(session, account_id=account_id, room_id=room.id, title=f"💬 {title}")


def drop_room_for_thread(session, account_id: int, thread_id: int) -> None:
    """删聊天会话时把它的全部窗口一起删：AI 控制会话 + Telegram 话题。Telegram 删不掉就抛，
    调用方别继续删聊天（让用户能重试）。"""
    for room in _rooms_of_thread(session, account_id, thread_id):
        if room.telegram_thread_id is not None and room.telegram_destination_id is not None:
            delete_topic_for_destination(
                session, account_id=account_id, destination_id=room.telegram_destination_id,
                thread_id=room.telegram_thread_id)
            for record in list_platform_rooms(session, account_id, owner_kind=KIND_CHAT, owner_id=thread_id):
                if record.room_id == room.telegram_thread_id:
                    forget_room(session, record.id, account_id=account_id)
        delete_room(session, account_id=account_id, room_id=room.id)


def _rooms_of_thread(session, account_id: int, thread_id: int) -> list[RoomDTO]:
    return [r for r in list_rooms(session, account_id=account_id) if r.chat_thread_id == thread_id]
