"""domain/chat_threads 的业务逻辑：「AI 聊文献」会话 + 消息的存表。

本模块**不认识** `caps.pdftext`/`domain.pdf_chunks`/任何 LLM adapter——检索和
模型调用是 `features/ai_chat` 的职责，这里只回答"这个账号名下这篇文献的
会话长什么样"。

和 `domain.attachments`/`domain.jobs` 一样，函数接收调用方传入的 `Session`，
自己不建 session、不 commit、不 rollback（约定见 `domain/accounts/service.py`）。

**会话按账号私有**：`get_thread`/`list_threads_for_work` 都要求调用方给
`account_id`，查不到或不是这个账号的会话一律当"不存在"处理（`ChatThreadNotFound`），
不区分"真不存在"和"是别人的"——区分了就是在告诉调用方"这个 id 被别人用着"，
等于泄露别的账号的存在。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from domain.chat_threads.models import ChatMessage, ChatThread
from infra.errors import NotFound


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class ChatThreadNotFound(NotFound):
    code = "chat_thread_not_found"


@dataclass(frozen=True)
class ChatThreadDTO:
    id: int
    work_id: int
    account_id: int
    title: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ChatMessageDTO:
    id: int
    thread_id: int
    role: str
    content: str
    citations: list
    created_at: datetime


def _thread_dto(row: ChatThread) -> ChatThreadDTO:
    return ChatThreadDTO(
        id=row.id,
        work_id=row.work_id,
        account_id=row.account_id,
        title=row.title,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _message_dto(row: ChatMessage) -> ChatMessageDTO:
    return ChatMessageDTO(
        id=row.id,
        thread_id=row.thread_id,
        role=row.role,
        content=row.content,
        citations=row.citations,
        created_at=row.created_at,
    )


def _get_owned_thread_row(db: Session, thread_id: int, *, account_id: int) -> ChatThread:
    row = db.get(ChatThread, thread_id)
    if row is None or row.account_id != account_id:
        raise ChatThreadNotFound(f"会话不存在：{thread_id}")
    return row


def create_thread(db: Session, *, work_id: int, account_id: int) -> ChatThreadDTO:
    row = ChatThread(work_id=work_id, account_id=account_id)
    db.add(row)
    db.flush()
    return _thread_dto(row)


def get_thread(db: Session, thread_id: int, *, account_id: int) -> ChatThreadDTO:
    return _thread_dto(_get_owned_thread_row(db, thread_id, account_id=account_id))


def list_threads_for_work(db: Session, *, work_id: int, account_id: int) -> list[ChatThreadDTO]:
    """这个账号在这篇文献下的全部会话，**最近聊过的排最前面**——
    `append_message` 每次都会碰 `updated_at`，所以这个排序反映的是"最后一次
    问答"，不是"创建时间"。
    """
    rows = db.scalars(
        select(ChatThread)
        .where(ChatThread.work_id == work_id, ChatThread.account_id == account_id)
        .order_by(ChatThread.updated_at.desc())
    )
    return [_thread_dto(row) for row in rows]


def rename_thread(db: Session, thread_id: int, *, account_id: int, title: str) -> ChatThreadDTO:
    """用户主动改名。空字符串/纯空白当"清掉自定义名字"——列表重新回去显示
    从第一条用户消息算出来的那个标签，不存一个空字符串当"标题"。"""
    row = _get_owned_thread_row(db, thread_id, account_id=account_id)
    title = title.strip()
    row.title = title or None
    db.flush()
    return _thread_dto(row)


def delete_thread(db: Session, thread_id: int, *, account_id: int) -> None:
    """删会话连带删它的全部消息——没有 DB 级联，手动先删子表。"""
    row = _get_owned_thread_row(db, thread_id, account_id=account_id)
    db.execute(delete(ChatMessage).where(ChatMessage.thread_id == row.id))
    db.delete(row)
    db.flush()


def append_message(
    db: Session, thread_id: int, *, role: str, content: str, citations: list | None = None
) -> ChatMessageDTO:
    """给一个会话追加一条消息，顺手把会话的 `updated_at` 顶到现在——
    `list_threads_for_work` 的排序就靠这一下。

    本函数**不校验 `account_id`**：调用方（`features/ai_chat`）在进入这个
    函数之前，自己的 `thread_id` 已经是从 `get_thread`/`create_thread` 拿到的，
    这里再查一遍账号归属是重复的边界检查，没有第二个调用方会绕过前面那道闸
    直接喊 `append_message`。
    """
    thread = db.get(ChatThread, thread_id)
    if thread is None:
        raise ChatThreadNotFound(f"会话不存在：{thread_id}")
    message = ChatMessage(thread_id=thread_id, role=role, content=content, citations=citations or [])
    db.add(message)
    thread.updated_at = _utcnow()
    db.flush()
    return _message_dto(message)


def list_messages(db: Session, thread_id: int) -> list[ChatMessageDTO]:
    """一个会话里的全部消息，按时间正序（对话原本的顺序）。不校验账号归属，
    理由同 `append_message`。"""
    rows = db.scalars(
        select(ChatMessage).where(ChatMessage.thread_id == thread_id).order_by(ChatMessage.created_at)
    )
    return [_message_dto(row) for row in rows]



def list_threads_for_account(db: Session, *, account_id: int) -> list[ChatThreadDTO]:
    """这个账号的全部聊文献会话（不分文献），最近聊过的在前。"""
    rows = db.scalars(select(ChatThread).where(ChatThread.account_id == account_id)
                      .order_by(ChatThread.updated_at.desc(), ChatThread.id.desc()))
    return [_thread_dto(row) for row in rows]


def search_thread_messages(db: Session, *, account_id: int, query: str) -> dict[int, list[ChatMessageDTO]]:
    """在**自己的**聊天内容里按关键词找（大小写不敏感，通配符按字面）。返回 {会话 id: [命中的消息]}。"""
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = db.scalars(
        select(ChatMessage).join(ChatThread, ChatThread.id == ChatMessage.thread_id)
        .where(ChatThread.account_id == account_id, ChatMessage.content.ilike(f"%{escaped}%", escape="\\"))
        .order_by(ChatMessage.id))
    hits: dict[int, list[ChatMessageDTO]] = {}
    for row in rows:
        hits.setdefault(row.thread_id, []).append(_message_dto(row))
    return hits
