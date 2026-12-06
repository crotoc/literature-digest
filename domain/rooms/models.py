"""domain/rooms 的 ORM 模型：一张表记下「系统在某个目的地的群里替某个东西开的房间」。

房间 = Telegram 论坛话题 / Discord thread 这类「一块独立的聊天区」。目前两类主人：
`intent`（意图专属推送话题）和 `chat`（一场 AI 聊文献的会话）。主人 id 不建外键：
主人被删了房间也不一定跟着没（Telegram 里那个话题还在），留着这行才删得掉它。
"""

from datetime import UTC, datetime

from sqlalchemy import String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from infra.db import Base


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class Room(Base):
    __tablename__ = "rooms"
    __table_args__ = (UniqueConstraint("owner_kind", "owner_id", "destination_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(index=True)   # 跨 domain 引用，刻意不建 FK；按账号私有
    owner_kind: Mapped[str] = mapped_column(String(16))   # "intent" | "chat"
    owner_id: Mapped[int]                                  # 跨 domain 引用，刻意不建 FK
    destination_id: Mapped[int] = mapped_column(index=True)
    #: 平台那边的房间 id（Telegram = message_thread_id）；0 = 试过开、平台明确拒绝（别重试）
    room_id: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)
