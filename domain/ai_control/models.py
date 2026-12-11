"""domain/ai_control 的 ORM 模型：桌面「AI 控制」页和命令机器人之间的收发箱。

页面（Web 进程）和 Agent（机器人进程）不直接通话，只通过这两张表交接：
用户在页面上说的话写成一条 `direction="in"`，机器人取走处理、把回复写成 `direction="out"`，
页面轮询读出来。所以重启任何一边都不丢消息。

`room_id=None` 是「命令」那一栏（对应 Telegram 的命令话题）；非空是一场 AI 聊文献的会话。
"""

from datetime import UTC, datetime

from sqlalchemy import Boolean, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from infra.db import Base


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class AiControlRoom(Base):
    __tablename__ = "ai_control_rooms"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(index=True)   # 跨 domain 引用，刻意不建 FK
    title: Mapped[str] = mapped_column(String(200))
    #: "open" | "closed"（聊完了）| "archived"（用户在列表里关闭，只收起）
    status: Mapped[str] = mapped_column(String(8), default="open")
    #: 这场会话在 Telegram 里的话题：`off` 不镜像（没配 Telegram / 话题被删）、`pending` 等着建、
    #: `linked` 已建好（`telegram_thread_id` 非空）。桌面和 Telegram 是同一份对话的两个窗口。
    telegram_state: Mapped[str] = mapped_column(String(8), default="off")
    telegram_thread_id: Mapped[int | None] = mapped_column(nullable=True)
    telegram_destination_id: Mapped[int | None] = mapped_column(nullable=True)
    #: 这场会话对应的「聊文献」会话（chat_threads.id，跨 domain 引用，不建 FK）——话题要登记进
    #: `rooms` 表才能被 `rooms-rm` 删掉，登记的主人 id 就是它
    chat_thread_id: Mapped[int | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)


class AiControlMessage(Base):
    __tablename__ = "ai_control_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(index=True)
    room_id: Mapped[int | None] = mapped_column(ForeignKey("ai_control_rooms.id"), index=True, nullable=True)
    direction: Mapped[str] = mapped_column(String(3))     # "in"（用户→机器人）| "out"（机器人→用户）
    #: "text" | "button" | "note"（机器人记忆，不在界面显示）| "summary"（早期对话的压缩摘要，界面可见）
    kind: Mapped[str] = mapped_column(String(8))
    body: Mapped[str] = mapped_column(Text, default="")   # text：正文；button：回调数据
    buttons: Mapped[str | None] = mapped_column(Text, nullable=True)   # out：JSON，行→[标签, 数据]
    buttons_used: Mapped[bool] = mapped_column(Boolean, default=False)  # out：按钮点过了，页面不再显示
    handled: Mapped[bool] = mapped_column(Boolean, default=False)       # in：机器人取走了
    origin: Mapped[str] = mapped_column(String(8), default="agent")     # "web" | "telegram" | "agent"
    #: 已经显示在 Telegram 那一侧了（来自 Telegram 的天然为真；其余由镜像线程发出去后置真）
    tg_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    tg_message_id: Mapped[int | None] = mapped_column(nullable=True)    # 镜像到 Telegram 后的消息 id（摘按钮要用）
    tg_attempts: Mapped[int] = mapped_column(default=0)                 # 镜像失败次数，超限放弃，别无限重试
    tg_buttons_cleared: Mapped[bool] = mapped_column(Boolean, default=False)  # Telegram 那条消息上的按钮已摘
    #: kind="summary"：这份摘要已经覆盖到哪条「记忆」消息（含）；其余 kind 不用
    ref_id: Mapped[int | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)


class AiControlSegment(Base):
    """命令对话的一段（目录里的一行）。原文仍在 `ai_control_messages`，这里只记范围和「卡片」。

    切段是机械规则（停顿过久 / 太长 / 用户说换话题），话题不是切法而是标签。设计见
    Obsidian `refs/ai-control-history-design.md`。
    """

    __tablename__ = "ai_control_segments"
    #: 网页和机器人可能同时在切段：同一段只许落一次
    __table_args__ = (UniqueConstraint("account_id", "first_message_id", name="uq_ai_control_segment_start"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(index=True)
    first_message_id: Mapped[int] = mapped_column()
    last_message_id: Mapped[int] = mapped_column()
    started_at: Mapped[datetime] = mapped_column()
    ended_at: Mapped[datetime] = mapped_column()
    title: Mapped[str] = mapped_column(String(200), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[str] = mapped_column(Text, default="")          # 空格分隔的话题标签
    work_ids: Mapped[str] = mapped_column(Text, default="")      # 空格分隔，段里提到过的 id=N
    described: Mapped[bool] = mapped_column(Boolean, default=False)   # AI 写过卡片了没有
    describe_attempts: Mapped[int] = mapped_column(default=0)
