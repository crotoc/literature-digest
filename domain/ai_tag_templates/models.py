"""domain/ai_tag_templates 的 ORM 模型：AI 打标签模板。

一行 = 一个模板，和 `domain/ai_reviews.AiReviewTemplate` 同形（名字 + 自然语言
`description` + 给模型的 `instruction` + 启停 + 顺序）。**没有对应的"小节"表**：
点评的小节是要展示、可以手改的一段正文，而打标签的产出就是标签本身——
`domain.tags` 的 `Tag`/`WorkTag` 已经能完整表达"这篇有这个标签"，不需要再建一张
表去记录"这个标签是哪个模板提的"（2026-11-10 定：模板数量少、语义可读，这类
溯源需求出现了再加）。

只有本模块的 service.py 能 import 这里的东西，约定同 `domain/ai_reviews`。
"""

from datetime import UTC, datetime

from sqlalchemy import Boolean, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from infra.db import Base


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class AiTagTemplate(Base):
    __tablename__ = "ai_tag_templates"
    __table_args__ = (UniqueConstraint("account_id", "name", name="uq_ai_tag_template_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK

    #: 模板名，账号内唯一。
    name: Mapped[str] = mapped_column(String(200))
    #: 自然语言描述："我想要 AI 按什么角度打标签"。
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    #: 这段 `instruction` 是从哪一句描述编译出来的（空 = 手写的，或者还没编译）。
    #: 三种状态同 `AiReviewTemplate.instruction_from_description`。
    instruction_from_description: Mapped[str] = mapped_column(
        Text, default="", server_default=""
    )
    #: 给模型的要求。允许为空——空时打标签直接拿 `description` 当要求用
    #: （见 `service.effective_instruction`）。
    instruction: Mapped[str] = mapped_column(Text, default="")

    #: 选中了 = 这次打标签要不要用这个模板的要求。
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    #: 设置页里排第几。
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(insert_default=_utcnow, onupdate=_utcnow)
