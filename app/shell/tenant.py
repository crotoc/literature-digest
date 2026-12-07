"""分库之后「要跨自己几个文库做一件事」的公共小工具。单库布局下行为和直接查一样。"""

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy.orm import Session

from domain.chat_threads import ChatThreadNotFound, get_thread
from domain.libraries import list_libraries_for_account
from infra.db import bind_library


def each_library(session: Session, account_id: int) -> Iterator[int]:
    """依次把会话指到这个账号能访问的每个文库上。"""
    for library in list_libraries_for_account(session, account_id):
        bind_library(session, library.id)
        yield library.id


def bind_library_of_thread(session: Session, account_id: int, thread_id: int) -> None:
    """只知道聊天会话编号时，找到它在哪个文库并绑定。找不到就停在最后一个文库上，
    调用方随后的 `get_thread` 照常报「会话不存在」。"""
    for _library_id in each_library(session, account_id):
        try:
            get_thread(session, thread_id, account_id=account_id)
        except ChatThreadNotFound:
            continue
        return
