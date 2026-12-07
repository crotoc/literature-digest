"""domain/chat_threads。详见 contract.py。"""

from domain.chat_threads.contract import (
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
