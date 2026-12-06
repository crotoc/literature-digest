"""domain/ai_control 的 ORM 模型：桌面「AI 控制」页和命令机器人之间的收发箱。

页面（Web 进程）和 Agent（机器人进程）不直接通话，只通过这两张表交接：
用户在页面上说的话写成一条 `direction="in"`，机器人取走处理、把回复写成 `direction="out"`，
页面轮询读出来。所以重启任何一边都不丢消息。

`room_id=None` 是「命令」那一栏（对应 Telegram 的命令话题）；非空是一场 AI 聊文献的会话。
"""

from datetime import UTC, datetime

from sqlalchemy import Boolean, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from infra.db import Base


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class AiControlRoom(Base):
    __tablename__ = "ai_control_rooms"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(index=True)   # 跨 domain 引用，刻意不建 FK
    title: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(8), default="open")   # "open" | "closed"
    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)


class AiControlMessage(Base):
    __tablename__ = "ai_control_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(index=True)
    room_id: Mapped[int | None] = mapped_column(ForeignKey("ai_control_rooms.id"), index=True, nullable=True)
    direction: Mapped[str] = mapped_column(String(3))     # "in"（用户→机器人）| "out"（机器人→用户）
    kind: Mapped[str] = mapped_column(String(8))          # "text" | "button"
    body: Mapped[str] = mapped_column(Text, default="")   # text：正文；button：回调数据
    buttons: Mapped[str | None] = mapped_column(Text, nullable=True)   # out：JSON，行→[标签, 数据]
    buttons_used: Mapped[bool] = mapped_column(Boolean, default=False)  # out：按钮点过了，页面不再显示
    handled: Mapped[bool] = mapped_column(Boolean, default=False)       # in：机器人取走了
    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)
