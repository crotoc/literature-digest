"""domain/ai_reviews 的 ORM 模型：AI 点评模板 + 每篇文献按模板生成的那几节。

两张表的关系：一个账号有若干 `AiReviewTemplate`（**一行 = 一个模板**：名字 +
一段自然语言描述 + 给模型的要求），`enabled` 的那些就是"这次点评用哪几个
模板"；每次对一篇文献点评，每个选中的模板产出一行 `AiReviewSection`——
那个模板写出来的一段。

**一行是一个模板，不是模板里的一节**（用户 2026-10-21 纠正："这个模板和
intention 一样，可以建立多条……我是指的多个模板"）。所以模板和
`domain/intents` 同形：可以建多条、各自起名、各自启停，用自然语言写一段
`description` 说想要什么样的点评，再让 AI 把它编译成 `instruction`。模板
**没有子表**——一个模板写出一段，卡片上一段一个标题。

**为什么小节要单独一张表，不写进 `domain/works`**：`features/ai_enrichment`
的模块说明里早就定了"`domain/works` 没有、也不该新增 AI 专用字段"。而且小节
是**用户可以改的内容**——改完要能存下来，这和 `record_provenance` 那条"只追加
不覆盖的历史记录"语义正好相反（历史不该被编辑）。所以点评结果仍然会追加一条
provenance 当历史，**当前这一版**存在这里。

只有本模块的 service.py 能 import 这里的东西。跨 domain 的引用
（`account_id`、`library_id`、`work_id`）刻意不建数据库外键，约定见
`domain/libraries/README.md`「`LibraryMember.account_id` 刻意不是数据库外键」
一节；`AiReviewSection.template_id` 在本模块内部，是真 FK。

**`template_id` 可以为空**：模板被删掉时，已经生成（而且可能被用户手改过）的
小节**不跟着删**——那是用户的内容。删模板只是把这些行的 `template_id` 置空，
它们靠 `heading` 快照继续显示，用户可以逐条删掉。
"""

from datetime import UTC, datetime

from sqlalchemy import Boolean, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from infra.db import Base


def _utcnow() -> datetime:
    """朴素（无 tzinfo）UTC 时间——原因见 domain/accounts/models.py 同名函数的
    docstring。"""
    return datetime.now(UTC).replace(tzinfo=None)


class AiReviewTemplate(Base):
    __tablename__ = "ai_review_templates"
    #: 同名两个模板会在卡片上渲染出两个一模一样的小节标题，分不清谁是谁。
    __table_args__ = (UniqueConstraint("account_id", "name", name="uq_ai_review_template_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK

    #: 模板名。同时是卡片上那一段的标题。
    name: Mapped[str] = mapped_column(String(200))
    #: 自然语言描述："我想要什么样的点评"。= `domain/intents.question_text`：
    #: 人话写在这里，`instruction` 是 AI 从它编译出来的结果。
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    #: **这段 `instruction` 是从哪一句描述编译出来的。** 空 = 不是 AI 生成的
    #: （手写的，或者压根没有要求）。
    #:
    #: 为什么存一句话而不是一个 `instruction_from_ai` 布尔：布尔只答得了"是不是
    #: AI 写的"，而用户真正会撞上的是**描述改了、要求还是旧的**（用户
    #: 2026-10-21："ai 还要可以重新生成，因为我有可能改描述啊"）。存下当时那句
    #: 描述，三种状态就都能如实说出来：
    #:   空                  → 要求是手写的
    #:   == 现在的 description → ✨ AI 生成，还对得上
    #:   != 现在的 description → ✨ 生成过，但描述后来改了，建议重新生成
    #:
    #: 手改 `instruction` 的时候页面会把它清空（见模板里那个 `oninput`）——
    #: 手改过就不该再声称"这是 AI 写的"。
    instruction_from_description: Mapped[str] = mapped_column(
        Text, default="", server_default=""
    )
    #: 给模型的要求（这一段写什么、多长、什么口气）。AI 编译出来的，也可以
    #: 手改——手改那条路 = `Intent.query_override`。
    #:
    #: **允许为空**：空的时候点评直接拿 `description` 当要求用（见
    #: `service.effective_instruction`）。不这么做的话，"描述填好了但还没
    #: 编译"就是一个存不下来、也用不了的死状态——而编译要联网、要先配好 AI
    #: 连接，不该成为保存一个模板的前置条件。
    #:
    #: 这一列刻意**没有** `server_default`：加了的话 `create_all` 建出来的
    #: DEFAULT 和基线迁移里的不一样，`scripts/check_schema_matches_migrations.py`
    #: 会报漂移。已有行的 instruction 本来都非空，不需要 DB 兜底。
    instruction: Mapped[str] = mapped_column(Text, default="")

    #: = "选中了"。点评时只用 enabled 的那些模板。用户要的"选多个"就是这一列
    #: ——不另开一个 `selected`：两个布尔列必然有一天语义重叠（"启用但没选中"
    #: 是什么意思？），`domain/intents` 同款场景也只有一个 `enabled`。
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    #: 这个模板写出来的那一段在卡片上排第几。
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(insert_default=_utcnow, onupdate=_utcnow)


class AiReviewSection(Base):
    __tablename__ = "ai_review_sections"
    #: 一篇文献 × 一个模板 = 当前只有一段（重新点评是覆盖，不是追加——历史在
    #: provenance 里）。`template_id` 为空的孤立小节不受这条约束（SQL 里多个
    #: NULL 互不相同），正是我们要的：模板删了之后那些行各自独立存在。
    __table_args__ = (UniqueConstraint("work_id", "template_id", name="uq_ai_review_section"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK
    work_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK
    template_id: Mapped[int | None] = mapped_column(
        ForeignKey("ai_review_templates.id"), index=True, nullable=True
    )

    #: 生成那一刻模板叫什么名字的**快照**。模板后来改名/删掉了，这一节仍然
    #: 显示它当时的标题——重命名一个模板不该把已经写好的内容的标题换掉。
    heading: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text, default="", server_default="")

    #: 用户手动改过。两个用处：卡片上标一句"手动改过"，以及重新点评时默认
    #: **跳过**这些小节（不然用户改了半天的字会被下一次点评悄悄盖掉）。
    edited: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    #: 生成它的模型（手写的那部分为空）。
    model: Mapped[str | None] = mapped_column(String(160))
    #: 生成那一刻模板的顺序快照——卡片上按它排，这样模板后来调序不会让
    #: 已有的小节跳位置。
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(insert_default=_utcnow, onupdate=_utcnow)
