"""domain/naming 的业务逻辑：附件命名模板的 CRUD + "哪条生效"。

本模块**不认识方括号语法**，也不知道有哪些合法占位——它不 import
`caps/template`、也不 import `caps/bibformats`。`pattern` 对它就是一个字符串。
校验在 `features/uploading`（那里才知道上传时能填出哪些值）。

本模块的函数全部接收调用方传入的 `Session`，自己不建 session、不 commit、
不 rollback——约定同 `domain/accounts/service.py`。

**没有数量上限**：和标签/分组一样，一条模板没有任何按条计算的代价（不像
`domain/ai_reviews.MAX_TEMPLATES`——那个上限是因为点评要一次 LLM 请求写完
全部选中模板，和数量直接相关）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from domain.naming.models import NamingTemplate
from infra.errors import NotFound

_UNSET = object()


class NamingTemplateNotFound(NotFound):
    code = "naming_template_not_found"


@dataclass(frozen=True)
class NamingTemplateDTO:
    id: int
    account_id: int
    name: str
    pattern: str
    other_pattern: str
    is_active: bool
    created_at: datetime
    updated_at: datetime


def _to_dto(row: NamingTemplate) -> NamingTemplateDTO:
    return NamingTemplateDTO(
        id=row.id,
        account_id=row.account_id,
        name=row.name,
        pattern=row.pattern,
        other_pattern=row.other_pattern,
        is_active=bool(row.is_active),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _row(db: Session, template_id: int) -> NamingTemplate:
    row = db.get(NamingTemplate, template_id)
    if row is None:
        raise NamingTemplateNotFound(f"命名模板不存在：{template_id}")
    return row


def _clean(value: str, *, what: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError(f"{what}不能为空")
    return text


def _name_taken(db: Session, *, account_id: int, name: str, exclude_id: int | None = None) -> bool:
    stmt = select(NamingTemplate.id).where(
        NamingTemplate.account_id == account_id, NamingTemplate.name == name
    )
    if exclude_id is not None:
        stmt = stmt.where(NamingTemplate.id != exclude_id)
    return db.scalars(stmt).first() is not None


def list_naming_templates(db: Session, *, account_id: int) -> list[NamingTemplateDTO]:
    """这个账号的全部命名模板，**按 id = 加进来的顺序**。

    没有 `sort_order`：几条之间互不影响，顺序不改变任何行为（见 models.py）。
    """
    rows = db.scalars(
        select(NamingTemplate)
        .where(NamingTemplate.account_id == account_id)
        .order_by(NamingTemplate.id.asc())
    ).all()
    return [_to_dto(row) for row in rows]


def get_naming_template(db: Session, template_id: int) -> NamingTemplateDTO:
    return _to_dto(_row(db, template_id))


def active_naming_template(db: Session, *, account_id: int) -> NamingTemplateDTO | None:
    """生效的那一条，**没有就是 None**（= 保留原始文件名）。

    `None` 是一个正常答案，不是异常：这个功能的默认状态就是"不改名"。
    """
    row = db.scalars(
        select(NamingTemplate).where(
            NamingTemplate.account_id == account_id, NamingTemplate.is_active.is_(True)
        )
    ).first()
    return _to_dto(row) if row else None


def create_naming_template(
    db: Session, *, account_id: int, name: str, pattern: str, other_pattern: str = "", is_active: bool = False
) -> NamingTemplateDTO:
    """加一条。

    `is_active` 由调用方显式决定，**本模块不替它判断"是不是第一条"**——"加第一条
    就直接生效"是产品决定，住在 `features/uploading.add_naming_template` 里
    （和 `features/fulltext.add_proxy` 同一个分工）。
    """
    clean_name = _clean(name, what="模板名")
    clean_pattern = _clean(pattern, what="命名模板")
    if _name_taken(db, account_id=account_id, name=clean_name):
        raise ValueError(f"已经有一条叫「{clean_name}」的命名模板了")
    if is_active:
        _demote_all(db, account_id=account_id)
    row = NamingTemplate(
        account_id=account_id, name=clean_name, pattern=clean_pattern, other_pattern=other_pattern.strip(),
        is_active=is_active
    )
    db.add(row)
    db.flush()
    return _to_dto(row)


def update_naming_template(
    db: Session, template_id: int, *, name: str | object = _UNSET, pattern: str | object = _UNSET,
    other_pattern: str | object = _UNSET,
) -> NamingTemplateDTO:
    """改名字 / 改 pattern。**不传的不动**（部分更新）。

    `is_active` 不在这里：它有自己的按钮，而那个按钮是从一屏可能已经过期的
    HTML 上点的，必须传目标值（§39.G2）。混进这个部分更新里的话，用户只改了
    个名字就可能悄悄把生效那条换掉（§38.3 踩过的那个坑）。
    """
    row = _row(db, template_id)
    if name is not _UNSET:
        clean_name = _clean(str(name), what="模板名")
        if _name_taken(db, account_id=row.account_id, name=clean_name, exclude_id=row.id):
            raise ValueError(f"已经有一条叫「{clean_name}」的命名模板了")
        row.name = clean_name
    if pattern is not _UNSET:
        row.pattern = _clean(str(pattern), what="命名模板")
    if other_pattern is not _UNSET:
        row.other_pattern = str(other_pattern).strip()
    db.flush()
    return _to_dto(row)


def _demote_all(db: Session, *, account_id: int) -> int:
    """把这个账号所有行的 `is_active` 降下来，返回真的改了几行。"""
    changed = 0
    for row in db.scalars(
        select(NamingTemplate).where(
            NamingTemplate.account_id == account_id, NamingTemplate.is_active.is_(True)
        )
    ).all():
        row.is_active = False
        changed += 1
    if changed:
        db.flush()
    return changed


def set_active_naming_template(db: Session, template_id: int) -> NamingTemplateDTO:
    """让这一条生效（别的自动降下来）。

    **传的是目标，不是"翻一下"**（§39.G2）。已经是生效的那条再点一次 = 什么都
    不变，不报错。
    """
    row = _row(db, template_id)
    _demote_all(db, account_id=row.account_id)
    row.is_active = True
    db.flush()
    return _to_dto(row)


def clear_active_naming_template(db: Session, *, account_id: int) -> bool:
    """一条都不生效 = 保留原始文件名。返回"本来有没有生效的那条"。"""
    return _demote_all(db, account_id=account_id) > 0


def delete_naming_template(db: Session, template_id: int) -> str:
    """删一条，返回它的名字（给提示文案用）。

    删掉的正好是生效那条时，**不自动把别的某一条顶上来**：退到"随便另一条"去给
    文件改名没有任何人想要。于是回到"保留原始文件名"——那是这个功能的默认状态，
    而且用户在卡片上看得出来（一个 ★ 都没有）。
    """
    row = _row(db, template_id)
    name = row.name
    db.delete(row)
    db.flush()
    return name
