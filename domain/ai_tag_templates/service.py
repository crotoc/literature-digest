"""domain/ai_tag_templates 的业务逻辑：AI 打标签模板的 CRUD。

一行 = 一个模板，形状同 `domain/ai_reviews`：名字 + 一段自然语言 `description`
（我想要 AI 按什么角度打标签）+ `instruction`（给模型的要求，AI 从描述编译出来、
也可以手改）。

本模块**不认识 LLM**——不知道 provider、不知道怎么拼 prompt、也不知道"多个启用
模板的要求怎么合并进一次请求"（那是 `features/ai_enrichment` 的编排）。这里只
回答"有哪些模板、选中了哪几个、这段要求是什么"。

本模块的函数全部接收调用方传入的 `Session`，自己不建 session、不 commit、不
rollback——约定同 `domain/ai_reviews`。

没有"小节"这一层，所以也没有 `upsert_section`/`sections_for_works` 之类的
对应物：产出直接是 `domain.tags` 里的标签关联，不是这个模块要存的内容。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from domain.ai_tag_templates.models import AiTagTemplate
from infra.errors import NotFound

_UNSET = object()

#: 一个账号最多几个标签模板。这里的风险和 `domain.ai_reviews.MAX_TEMPLATES`
#: 不是同一种——打标签不会"一个模板写一整段"，多个启用模板的 `instruction`
#: 只是一起拼进同一次"给我这篇文献的标签候选"请求，不存在"选多了某几个模板
#: 的产出被截断"的问题。设上限单纯是防止一个账号无限堆模板、把这个合并提示词
#: 拖得又长又重复，不是防截断——先按和点评模板一样的数字起步，真不够用再改。
MAX_TEMPLATES = 12


class TemplateNotFound(NotFound):
    code = "ai_tag_template_not_found"


class TooManyTemplates(ValueError):
    """模板数量到上限了。"""


@dataclass(frozen=True)
class TagTemplateDTO:
    id: int
    account_id: int
    name: str
    description: str
    instruction: str
    instruction_from_description: str
    enabled: bool
    sort_order: int
    created_at: datetime
    updated_at: datetime


def _template_dto(row: AiTagTemplate) -> TagTemplateDTO:
    return TagTemplateDTO(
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


def _get_template_row(db: Session, template_id: int) -> AiTagTemplate:
    row = db.get(AiTagTemplate, template_id)
    if row is None:
        raise TemplateNotFound(f"找不到标签模板 #{template_id}")
    return row


def _normalised_source(instruction: str, source: str) -> str:
    """要求是空的，它的"来源描述"就必须也是空的——理由同 `domain.ai_reviews`。"""
    return (source or "").strip() if (instruction or "").strip() else ""


def instruction_is_stale(template: TagTemplateDTO) -> bool:
    """这段要求是 AI 生成的，但描述后来改过了（该重新生成一次）。"""
    source = template.instruction_from_description.strip()
    return bool(source) and source != template.description.strip()


def instruction_is_ai_written(template: TagTemplateDTO) -> bool:
    """这段要求是 AI 写的（手改过的话页面会把来源清掉，就不算了）。"""
    return bool(template.instruction_from_description.strip())


def effective_instruction(template: TagTemplateDTO) -> str:
    """这个模板实际给模型的那段要求。编译过（或手写过）就用 `instruction`，
    否则退回用 `description` 本身。**这个 `or` 只允许存在于这一处**，理由同
    `domain.ai_reviews.effective_instruction`。"""
    return template.instruction or template.description


def get_template(db: Session, template_id: int) -> TagTemplateDTO:
    return _template_dto(_get_template_row(db, template_id))


def list_templates(db: Session, *, account_id: int) -> list[TagTemplateDTO]:
    """这个账号的全部标签模板，按 `sort_order` 再按 id（次序要稳定，理由同
    `domain.ai_reviews.list_templates`）。"""
    rows = db.scalars(
        select(AiTagTemplate)
        .where(AiTagTemplate.account_id == account_id)
        .order_by(AiTagTemplate.sort_order.asc(), AiTagTemplate.id.asc())
    ).all()
    return [_template_dto(row) for row in rows]


def list_selected_templates(db: Session, *, account_id: int) -> list[TagTemplateDTO]:
    """这次打标签要用哪几个模板的要求（= `enabled` 的那些，顺序同上）。"""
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
) -> TagTemplateDTO:
    """新建一个标签模板，默认追加到末尾。

    同名直接拒——设置页上两个同名模板分不清谁是谁。`description` 和
    `instruction` 至少要有一个，理由同 `domain.ai_reviews.create_template`。
    """
    name = name.strip()
    description = (description or "").strip()
    instruction = (instruction or "").strip()
    if not name:
        raise ValueError("模板名不能为空")
    if not description and not instruction:
        raise ValueError("描述和要求至少要填一个——这个模板要按什么角度打标签得告诉模型")

    existing = list_templates(db, account_id=account_id)
    if len(existing) >= MAX_TEMPLATES:
        raise TooManyTemplates(f"最多 {MAX_TEMPLATES} 个模板，先删掉几个再加")
    if any(t.name == name for t in existing):
        raise ValueError(f"已经有一个叫「{name}」的模板了")

    if sort_order is None:
        sort_order = (max((t.sort_order for t in existing), default=-1)) + 1

    row = AiTagTemplate(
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
) -> TagTemplateDTO:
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

    # 描述和要求一起校验——理由同 `domain.ai_reviews.update_template`：只看
    # 当前这一个参数的话，"把要求清成空、只留描述"会被单独拒掉，而那本来合法。
    new_description = row.description if description is _UNSET else (description or "").strip()
    new_instruction = row.instruction if instruction is _UNSET else (instruction or "").strip()
    if not new_description and not new_instruction:
        raise ValueError("描述和要求至少要填一个——这个模板要按什么角度打标签得告诉模型")
    row.description = new_description
    row.instruction = new_instruction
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


def move_template(db: Session, template_id: int, *, direction: str) -> list[TagTemplateDTO]:
    """上移/下移一位，返回重排之后的整列。整列重新编号（0..n-1），不是和邻居
    交换 `sort_order`——理由同 `domain.ai_reviews.move_template`。已经在头/尾
    就什么都不做，不报错（幂等）。
    """
    if direction not in ("up", "down"):
        raise ValueError(f"不认识的方向：{direction}")
    row = _get_template_row(db, template_id)
    ordered = list(
        db.scalars(
            select(AiTagTemplate)
            .where(AiTagTemplate.account_id == row.account_id)
            .order_by(AiTagTemplate.sort_order.asc(), AiTagTemplate.id.asc())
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
    """删模板。没有小节要处理——不像 `domain.ai_reviews`，这里删了就是删了。"""
    row = _get_template_row(db, template_id)
    db.delete(row)
    db.flush()
