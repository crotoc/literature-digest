"""domain/chat_threads 的 ORM 模型：「AI 聊文献」的会话 + 消息。

只有本模块的 service.py 能 import 这里的东西。`work_id`/`account_id` 跨
domain 引用，刻意不建外键（约定见 `domain/libraries/README.md`
「`LibraryMember.account_id` 刻意不是数据库外键」一节）；`ChatMessage.
thread_id` 是同 domain 内部引用（会话-消息关系），是真 FK，和
`domain/jobs.Job.parent_job_id` 同一个道理。

会话按账号私有：`account_id` 不是审计字段，是真正承重的过滤条件——
`service.py` 的每个查询函数都靠它决定"这个会话给不给看"。
"""

from datetime import UTC, datetime

from sqlalchemy import JSON, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from infra.db import Base


def _utcnow() -> datetime:
    """朴素（无 tzinfo）UTC 时间——原因见 domain/accounts/models.py 同名函数的
    docstring。"""
    return datetime.now(UTC).replace(tzinfo=None)


class ChatThread(Base):
    __tablename__ = "chat_threads"

    id: Mapped[int] = mapped_column(primary_key=True)
    work_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用（domain.works），刻意不建 FK
    account_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK；会话私有靠它过滤

    #: 用户自己改的名字。`None`/空串 = 没改过，列表上显示的标签照旧从第一条
    #: 用户消息截断算（`routes_chat._thread_label`）——不在这张表里存"算出来
    #: 的标签"，只存"用户主动覆盖"这一件事，和原来"不单独存 title 字段"的
    #: 理由（见 §⑥ handoff 的计划外记录）并不矛盾：这里存的不是重复数据，
    #: 是一个新事实（用户改过名）。
    title: Mapped[str | None] = mapped_column(String(80))

    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)
    #: 每次 `append_message` 都会碰它——会话列表按这个倒序，"最近聊过的排前面"。
    updated_at: Mapped[datetime] = mapped_column(insert_default=_utcnow, onupdate=_utcnow)


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[int] = mapped_column(ForeignKey("chat_threads.id"), index=True)

    role: Mapped[str] = mapped_column(String(16))  #: "user" | "assistant" | "system"
    content: Mapped[str] = mapped_column(Text())
    #: 检索命中的页码/片段，形如 `[{"page": 3, "snippet": "..."}, ...]`——
    #: 这是我们自己从 `domain.pdf_chunks.search` 的结果算出来的，不是解析模型
    #: 输出；"system" 角色的诚实兜底消息（零命中/没主 PDF）这里是空列表。
    citations: Mapped[list] = mapped_column(JSON, default=list)

    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)
