"""分库之后「要跨自己几个文库做一件事」的公共小工具。单库布局下行为和直接查一样。"""

from __future__ import annotations

from collections.abc import Callable, Iterator

from sqlalchemy.orm import Session

from domain.accounts import list_account_ids
from domain.chat_threads import ChatThreadNotFound, get_thread
from domain.libraries import list_libraries_for_account
from infra.db import bind_account, bind_library, is_routed


def scan_accounts(session: Session, query: Callable[[Session], list[int]]) -> list[int]:
    """「哪些账号需要处理」这类跨账号的查询：单库时一条查完；分库时挨个账号库问。
    （常驻进程改成每账号独立单元之后，这个函数只剩启动时用。）"""
    if not is_routed(session):
        return query(session)
    found: set[int] = set()
    for account_id in list_account_ids(session):
        bind_account(session, account_id)
        found.update(query(session))
    return sorted(found)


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
