"""domain/ai_reviews 的业务逻辑：AI 点评模板的 CRUD + 每篇文献那几节的存取。

**一行 = 一个模板**（不是模板里的一节，用户 2026-10-21 纠正），形状同
`domain/intents`：名字 + 一段自然语言 `description`（我想要什么样的点评）+
`instruction`（给模型的要求，AI 从描述编译出来、也可以手改）。一个模板在
点评里写出一段。

本模块**不认识 LLM**——它不知道 provider、不知道怎么拼 prompt、也不知道
"一次请求写完全部选中模板"这件事，更不知道怎么把描述编译成要求（那是
`features/ai_enrichment.compile_review_template`）。这里只回答"有哪些模板、
选中了哪几个、这篇文献现在有哪几节、这一节的字是什么"。

本模块的函数全部接收调用方传入的 `Session`，自己不建 session、不 commit、
不 rollback——约定同 `domain/accounts/service.py`。

**没有"推荐模板"**（2026-10-21 删掉的）。原来这里有一份 `DEFAULT_TEMPLATES`
和一个 `seed_default_templates`，设置页上有个「用推荐模板填一份」按钮，第一次
点评时服务端也会自己把它们填上。改成"用自然语言描述 + AI 编译成要求"之后这套
就多余了——用户的原话："现在不是使用自然语言描述加 ai 生成模式了么"。

而且那两个触发口（按钮 / 第一次点评自动填）是同一份数据的两个口子，留一个删
一个会变成"界面上看不见、却会在背后往库里写三行"。所以一起删。一个模板都没有
时点评照实报错（`features/ai_enrichment` 的 `NO_TEMPLATE_ERROR`），设置页的
空状态里给几句**示例描述**（纯文字，不落库）告诉人该写什么。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from domain.ai_reviews.models import AiReviewSection, AiReviewTemplate
from infra.errors import NotFound

_UNSET = object()

#: 一个账号最多几个模板。**不是防滥用，是防一次请求太大**：点评是一次 LLM
#: 调用要同时写出全部选中模板的那几段，而一个模板产出的是一整段（不是一句），
#: 选十几个的话输出会撞上模型自己的长度上限、后面几段直接缺。
#:
#: 这个数字的来历（别再来回改）：
#:   §36  12  —— 一行 = 点评里的一节（一节一两句）
#:   §37   6  —— 一行 = 一个模板（一行产出一整段，要写的东西变长了）
#:   §38  12  —— 用户 2026-10-21 push back："不可能上限只有六个"。核对过：点评
#:               确实是**一次**请求写全部（这是 §36 他自己要的"一次请求生成多个
#:               符合模板的总结"），一个模板一次请求的是**编译要求**那一步。
#:               他在知道代价之后选了"保持一次请求、把数字放宽到 12"。
#:
#: **所以这里的风险是已知且被接受的**：真选到十几个、而且每段都长的时候，后面
#: 几段可能被模型的输出上限截掉，而且**没有报错**。真撞上了别再调这个数字——
#: 该改成每个模板一次请求（`features/ai_enrichment` 那边的提示词和循环一起改，
#: 代价是元数据重复发 N 遍、耗时 N 倍）。
MAX_TEMPLATES = 12

class TemplateNotFound(NotFound):
    code = "ai_review_template_not_found"


class SectionNotFound(NotFound):
    code = "ai_review_section_not_found"


class TooManyTemplates(ValueError):
    """模板数量到上限了。"""


@dataclass(frozen=True)
class ReviewTemplateDTO:
    id: int
    account_id: int
    name: str
    #: 自然语言描述（我想要什么样的点评）。可以是空的——手写要求的那条路不需要它。
    description: str
    #: 给模型的要求。可以是空的，那时点评拿 `description` 当要求用
    #: （`effective_instruction`）。
    instruction: str
    #: 这段要求是从哪一句描述编译出来的。空 = 手写的 / 没有要求。页面拿它和
    #: 当前 `description` 比，决定那个 ✨ 徽标说什么（见 models.py 那段注释）。
    instruction_from_description: str
    enabled: bool
    sort_order: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ReviewSectionDTO:
    id: int
    library_id: int
    work_id: int
    template_id: int | None
    heading: str
    body: str
    edited: bool
    model: str | None
    sort_order: int
    created_at: datetime
    updated_at: datetime


def _template_dto(row: AiReviewTemplate) -> ReviewTemplateDTO:
    return ReviewTemplateDTO(
        id=row.id,
        account_id=row.account_id,
        name=row.name,
        description=row.description,
        instruction=row.instruction,
        instruction_from_description=row.instruction_from_description,
        enabled=row.enabled,
        sort_order=row.sort_order,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _section_dto(row: AiReviewSection) -> ReviewSectionDTO:
    return ReviewSectionDTO(
        id=row.id,
        library_id=row.library_id,
        work_id=row.work_id,
        template_id=row.template_id,
        heading=row.heading,
        body=row.body,
        edited=row.edited,
        model=row.model,
        sort_order=row.sort_order,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


# ── 模板 ─────────────────────────────────────────────────────────────────


def _get_template_row(db: Session, template_id: int) -> AiReviewTemplate:
    row = db.get(AiReviewTemplate, template_id)
    if row is None:
        raise TemplateNotFound(f"找不到点评模板 #{template_id}")
    return row


def _normalised_source(instruction: str, source: str) -> str:
    """要求是空的，它的"来源描述"就必须也是空的。

    不归一化的话会留下"没有要求、却记着是 AI 生成的"这种自相矛盾的行——然后
    徽标会照着它说瞎话。
    """
    return (source or "").strip() if (instruction or "").strip() else ""


def instruction_is_stale(template: ReviewTemplateDTO) -> bool:
    """这段要求是 AI 生成的，**但描述后来改过了**（所以该重新生成一次）。

    判定放在 domain 而不是模板里：页面上有两处要用它（行上那个徽标、编辑面板里
    那句提示），两份实现必然漂。
    """
    source = template.instruction_from_description.strip()
    return bool(source) and source != template.description.strip()


def instruction_is_ai_written(template: ReviewTemplateDTO) -> bool:
    """这段要求是 AI 写的（手改过的话页面会把来源清掉，就不算了）。"""
    return bool(template.instruction_from_description.strip())


def effective_instruction(template: ReviewTemplateDTO) -> str:
    """这个模板实际给模型的那段要求。

    编译过（或者手写过）就用 `instruction`，否则退回用 `description` 本身——
    描述已经是人话的要求了，模型照着写也能出东西，只是不如编译过的稳。

    **这个 `or` 只允许存在于这一处**：拼 prompt 的地方（features）、卡片上
    显示"这一段是按什么要求写的"的地方、以后任何别的消费者都读它。两处各写
    一个 `or` 的话，哪天规则变了（比如改成描述为空才退回）必然漂。
    """
    return template.instruction or template.description


def get_template(db: Session, template_id: int) -> ReviewTemplateDTO:
    """按 id 取一个模板。页面层要它做归属校验（模板是账号级的，`template_id`
    从页面上来、不可信）。"""
    return _template_dto(_get_template_row(db, template_id))


def list_templates(db: Session, *, account_id: int) -> list[ReviewTemplateDTO]:
    """这个账号的全部模板，按 `sort_order` 再按 id。

    **次序必须稳定**：`sort_order` 几乎一定有重复（默认都是追加到末尾的同一个
    号段、用户也可能把两个填成同一个数），只按它排的话两次渲染出来的小节顺序
    可能不一样。和 `domain/works.list_works` 加 `id` 兜底是同一条理由。
    """
    rows = db.scalars(
        select(AiReviewTemplate)
        .where(AiReviewTemplate.account_id == account_id)
        .order_by(AiReviewTemplate.sort_order.asc(), AiReviewTemplate.id.asc())
    ).all()
    return [_template_dto(row) for row in rows]


def list_selected_templates(db: Session, *, account_id: int) -> list[ReviewTemplateDTO]:
    """这次点评要生成哪几节（= `enabled` 的那些，顺序同上）。"""
    return [t for t in list_templates(db, account_id=account_id) if t.enabled]


def create_template(
    db: Session,
    *,
    account_id: int,
    name: str,
    description: str = "",
    instruction: str = "",
    instruction_from_description: str = "",
    enabled: bool = True,
    sort_order: int | None = None,
) -> ReviewTemplateDTO:
    """新建一个模板，默认追加到末尾。

    同名直接拒（表上有唯一约束）——两个同名模板在卡片上是两个一模一样的段
    标题，分不清谁是谁。

    `description` 和 `instruction` **至少要有一个**，哪个都行：只写描述的话
    点评直接拿描述当要求（`effective_instruction`），编译只是把它变得更稳。
    两个都空就没法告诉模型要写什么了，拒掉。
    """
    name = name.strip()
    description = (description or "").strip()
    instruction = (instruction or "").strip()
    if not name:
        raise ValueError("模板名不能为空")
    if not description and not instruction:
        raise ValueError("描述和要求至少要填一个——这个模板要写什么得告诉模型")

    existing = list_templates(db, account_id=account_id)
    if len(existing) >= MAX_TEMPLATES:
        raise TooManyTemplates(f"最多 {MAX_TEMPLATES} 个模板，先删掉几个再加")
    if any(t.name == name for t in existing):
        raise ValueError(f"已经有一个叫「{name}」的模板了")

    if sort_order is None:
        sort_order = (max((t.sort_order for t in existing), default=-1)) + 1

    row = AiReviewTemplate(
        account_id=account_id,
        name=name,
        description=description,
        instruction=instruction,
        instruction_from_description=_normalised_source(
            instruction, instruction_from_description
        ),
        enabled=enabled,
        sort_order=sort_order,
    )
    db.add(row)
    db.flush()
    return _template_dto(row)


def update_template(
    db: Session,
    template_id: int,
    *,
    name=_UNSET,
    description=_UNSET,
    instruction=_UNSET,
    instruction_from_description=_UNSET,
    enabled=_UNSET,
    sort_order=_UNSET,
) -> ReviewTemplateDTO:
    """改模板。**不动已经生成的那几节**——它们存着当时的标题快照，而用户可能
    已经手改过内容；改模板只影响下一次生成。"""
    row = _get_template_row(db, template_id)

    if name is not _UNSET:
        new_name = (name or "").strip()
        if not new_name:
            raise ValueError("模板名不能为空")
        if new_name != row.name and any(
            t.name == new_name for t in list_templates(db, account_id=row.account_id)
        ):
            raise ValueError(f"已经有一个叫「{new_name}」的模板了")
        row.name = new_name

    # 描述和要求**一起校验**：只看当前这一个参数的话，把要求清成空（打算只留
    # 描述）会被单独拒掉，而那本来是合法的。所以先算出改完之后的那一对，再看
    # 它们是不是都空了。
    new_description = row.description if description is _UNSET else (description or "").strip()
    new_instruction = row.instruction if instruction is _UNSET else (instruction or "").strip()
    if not new_description and not new_instruction:
        raise ValueError("描述和要求至少要填一个——这个模板要写什么得告诉模型")
    row.description = new_description
    row.instruction = new_instruction
    # 要求变了就必须跟着重算它的来源，否则徽标会凭旧数据说"这是 AI 写的"。
    # 只传了描述、没传要求时（比如 toggle 那条路）不动它。
    if instruction is not _UNSET or instruction_from_description is not _UNSET:
        row.instruction_from_description = _normalised_source(
            new_instruction,
            row.instruction_from_description
            if instruction_from_description is _UNSET
            else instruction_from_description,
        )

    if enabled is not _UNSET:
        row.enabled = bool(enabled)
    if sort_order is not _UNSET:
        row.sort_order = int(sort_order)

    db.flush()
    return _template_dto(row)


def move_template(
    db: Session, template_id: int, *, direction: str
) -> list[ReviewTemplateDTO]:
    """把一个模板在顺序里上移/下移一位，返回重排之后的整列。

    **整列重新编号（0..n-1），不是和邻居交换 `sort_order`。** 那两个数几乎一定
    会撞上（新建默认追加到同一个号段、用户以前也能手填），交换两个相等的数
    什么都不会变——而用户点了按钮却一动不动是最糟的那种"没反应"。重新编号之后
    `list_templates` 的 `(sort_order, id)` 稳定次序就真的等于用户看到的次序。

    已经在头/尾了就什么都不做，**不报错**：这个操作是幂等的，多点一下没坏处，
    为此弹一条错误提示只是噪音。
    """
    if direction not in ("up", "down"):
        raise ValueError(f"不认识的方向：{direction}")
    row = _get_template_row(db, template_id)
    ordered = list(
        db.scalars(
            select(AiReviewTemplate)
            .where(AiReviewTemplate.account_id == row.account_id)
            .order_by(AiReviewTemplate.sort_order.asc(), AiReviewTemplate.id.asc())
        ).all()
    )
    index = [r.id for r in ordered].index(row.id)
    target = index - 1 if direction == "up" else index + 1
    if 0 <= target < len(ordered):
        ordered[index], ordered[target] = ordered[target], ordered[index]
    for position, item in enumerate(ordered):
        item.sort_order = position
    db.flush()
    return [_template_dto(item) for item in ordered]


def delete_template(db: Session, template_id: int) -> None:
    """删模板。**已经生成的小节不跟着删**，只把它们的 `template_id` 置空。

    那些字可能是用户自己改过的——删一个模板不该把他写的东西一起扔掉。孤立的
    小节靠 `heading` 快照继续显示，可以逐条删（`delete_section`）。
    """
    row = _get_template_row(db, template_id)
    db.delete(row)
    db.flush()


def detach_template_sections(db: Session, template_id: int) -> None:
    """删模板前对**每个文库**调一次：小节在文库库里，模板在账号库里，一条语句跨不过去。"""
    for section in db.scalars(
        select(AiReviewSection).where(AiReviewSection.template_id == template_id)
    ).all():
        section.template_id = None
    db.flush()


# ── 小节 ─────────────────────────────────────────────────────────────────


def list_sections(db: Session, *, work_id: int) -> list[ReviewSectionDTO]:
    """一篇文献现在有哪几节，按 `sort_order` 再按 id（次序要稳定，理由同
    `list_templates`）。"""
    rows = db.scalars(
        select(AiReviewSection)
        .where(AiReviewSection.work_id == work_id)
        .order_by(AiReviewSection.sort_order.asc(), AiReviewSection.id.asc())
    ).all()
    return [_section_dto(row) for row in rows]


def sections_for_works(db: Session, *, work_ids: Sequence[int]) -> dict[int, list[ReviewSectionDTO]]:
    """一次查完一批文献的小节。

    列表页一页几十张卡片，逐篇查就是 N+1（provenance 那条已经是这样了，见
    `app/pages/library/context.py`）。这里用一条 `IN` 查询，空列表直接返回
    空字典、不发查询。
    """
    if not work_ids:
        return {}
    rows = db.scalars(
        select(AiReviewSection)
        .where(AiReviewSection.work_id.in_(list(work_ids)))
        .order_by(AiReviewSection.sort_order.asc(), AiReviewSection.id.asc())
    ).all()
    grouped: dict[int, list[ReviewSectionDTO]] = {}
    for row in rows:
        grouped.setdefault(row.work_id, []).append(_section_dto(row))
    return grouped


def get_section(db: Session, section_id: int) -> ReviewSectionDTO:
    return _section_dto(_get_section_row(db, section_id))


def _get_section_row(db: Session, section_id: int) -> AiReviewSection:
    row = db.get(AiReviewSection, section_id)
    if row is None:
        raise SectionNotFound(f"找不到点评小节 #{section_id}")
    return row


def upsert_section(
    db: Session,
    *,
    library_id: int,
    work_id: int,
    template_id: int,
    heading: str,
    body: str,
    model: str | None,
    sort_order: int,
) -> ReviewSectionDTO:
    """写入/覆盖"这篇文献 × 这个模板"的那一节（机器生成的那条路）。

    覆盖会把 `edited` 清回 False：这一节现在又是模型写的了。要不要覆盖
    用户手改过的内容，是**调用方**的决定（`features/ai_enrichment` 那边有个
    开关，默认不覆盖），这一层不替它判断——这里只负责"写进去"。
    """
    row = db.scalar(
        select(AiReviewSection).where(
            AiReviewSection.work_id == work_id, AiReviewSection.template_id == template_id
        )
    )
    if row is None:
        row = AiReviewSection(
            library_id=library_id,
            work_id=work_id,
            template_id=template_id,
            heading=heading,
            body=body,
            model=model,
            sort_order=sort_order,
        )
        db.add(row)
    else:
        row.heading = heading
        row.body = body
        row.model = model
        row.sort_order = sort_order
        row.edited = False
    db.flush()
    return _section_dto(row)


def save_section_body(db: Session, section_id: int, *, body: str) -> ReviewSectionDTO:
    """用户手改完存下来。**一律置 `edited=True`**，哪怕他把字改回了原样——
    这一列的意思是"这一节由人负责了"，而不是"内容和模型给的不一样"。"""
    row = _get_section_row(db, section_id)
    row.body = body
    row.edited = True
    row.model = None
    db.flush()
    return _section_dto(row)


def delete_section(db: Session, section_id: int) -> None:
    row = _get_section_row(db, section_id)
    db.delete(row)
    db.flush()
