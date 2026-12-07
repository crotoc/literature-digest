"""domain/chat_threads 的对外表面。外部只许 import 这里的东西，不碰 models.py。"""

from domain.chat_threads.service import (
    ChatMessageDTO,
    ChatThreadDTO,
    ChatThreadNotFound,
    append_message,
    create_thread,
    delete_thread,
    get_thread,
    list_messages,
    list_threads_for_account,
    list_threads_for_work,
    rename_thread,
    search_thread_messages,
)

__all__ = [
    "ChatMessageDTO",
    "ChatThreadDTO",
    "ChatThreadNotFound",
    "append_message",
    "create_thread",
    "delete_thread",
    "get_thread",
    "list_messages",
    "list_threads_for_account",
    "list_threads_for_work",
    "rename_thread",
    "search_thread_messages",
]
