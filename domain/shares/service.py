"""domain/shares 的业务逻辑：铸一条公开分享链接、按令牌找回它、撤销它。

本模块不认识 `domain.works.Work`（跨 domain，见 models.py 的说明）——它只
收发裸 `work_id: int`，从不 import `domain.works`。"这些 work_id 真的属于
这个库"由调用方（`app` 层，它手里已经有 `resolve_selection` 的结果）保证，
和 `domain/folders` 信任调用方传进来的 work_id 是同一个约定。

**本模块不回答"收件人能看到什么"**，它只存"这条链接覆盖哪几篇 + 两个开关
是开还是关"。把开关翻译成"该不该交出这个附件/这条笔记"是 `features/sharing`
的事——那需要同时认识 works/attachments/notes 三个 domain，而 domain 这一层
不许横向组合。

本模块的函数全部接收调用方传入的 `Session`，自己不建 session、不 commit、
不 rollback——约定见 domain/accounts/service.py 的同一段说明。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from caps.authn import lookup_prefix_of, new_token, verify_token
from domain.shares.models import Share, ShareWork
from infra.errors import AppError, NotFound

#: 令牌的可读前缀，生成出来长这样：`shr_8Kj2...`。给日志和用户一眼认出
#: "这是一条分享链接"，不是 API token、也不是密码重置码。
TOKEN_PREFIX = "shr"

#: 一条链接最多覆盖多少篇。
#:
#: 这不是产品口味，是公开端点的护栏：`/s/<token>` 不需要登录，而它要把这条
#: 链接覆盖的每一篇都渲染出来（每篇还各查一次标识符和附件——和文献库页同款
#: 的 N+1，那边由分页兜着，这边只能由这个上限兜着）。没有上限的话，一条
#: "全选所有筛选结果"铸出来的链接就是一个谁都能点的查询放大器。
#: 200 篇 ≈ 十页卡片，超过这个数那个页面本身也没法看了。
MAX_SHARE_WORKS = 200


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# ── 异常 ─────────────────────────────────────────────────────────────────


class ShareNotFound(NotFound):
    code = "share_not_found"


class ShareTooLarge(AppError):
    """一次要分享的文献太多，超过 `MAX_SHARE_WORKS`。"""

    status_code = 400
    code = "share_too_large"


class EmptyShare(AppError):
    """没选中任何文献就要分享。

    不默默铸一条空链接：收件人打开会看到一个空页面，而分享的人以为自己
    分享了东西——这种"成功了但什么都没有"比直接报错难查得多。
    """

    status_code = 400
    code = "empty_share"


# ── DTO ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ShareDTO:
    id: int
    library_id: int
    account_id: int
    token_prefix: str
    include_files: bool
    include_notes: bool
    created_at: datetime
    revoked_at: datetime | None
    work_count: int

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None


@dataclass(frozen=True)
class NewShare:
    """刚铸出来的一条分享。

    `token` 是**明文令牌，只有这一次存在**——入库的是它的哈希。调用方必须
    在这一次把它交给用户（拼成链接显示出来），之后谁都拿不回来。
    """

    share: ShareDTO
    token: str


def _to_dto(row: Share, *, work_count: int) -> ShareDTO:
    return ShareDTO(
        id=row.id,
        library_id=row.library_id,
        account_id=row.account_id,
        token_prefix=row.token_prefix,
        include_files=bool(row.include_files),
        include_notes=bool(row.include_notes),
        created_at=row.created_at,
        revoked_at=row.revoked_at,
        work_count=work_count,
    )


# ── 写 ───────────────────────────────────────────────────────────────────


def create_share(
    db: Session,
    *,
    library_id: int,
    account_id: int,
    work_ids: Sequence[int],
    include_files: bool = True,
    include_notes: bool = False,
) -> NewShare:
    """铸一条新的分享链接，覆盖 `work_ids` 这几篇。

    **每次调用都是一条全新的链接**，不去复用"这个库已有的那条"。理由有两条：
    一是令牌入库只有哈希，想复用也拿不回明文（见 models.py）；二是把一条
    已经发出去的链接改成指向另一批文献，对已经拿到它的人是无声的变化。

    `work_ids` 会去重并保持传入顺序（公开页按这个顺序渲染，而调用方给的
    就是用户在列表里看到的顺序）。
    """
    unique_ids = list(dict.fromkeys(int(w) for w in work_ids))
    if not unique_ids:
        raise EmptyShare("没有选中任何文献，没法生成分享链接")
    if len(unique_ids) > MAX_SHARE_WORKS:
        raise ShareTooLarge(f"一条分享链接最多 {MAX_SHARE_WORKS} 篇，这次选了 {len(unique_ids)} 篇")

    token = new_token(prefix=TOKEN_PREFIX)
    row = Share(
        library_id=library_id,
        account_id=account_id,
        token_prefix=token.lookup_prefix,
        token_hash=token.hashed,
        include_files=bool(include_files),
        include_notes=bool(include_notes),
    )
    db.add(row)
    db.flush()
    db.add_all([ShareWork(share_id=row.id, work_id=w) for w in unique_ids])
    db.flush()
    return NewShare(share=_to_dto(row, work_count=len(unique_ids)), token=token.plaintext)


def revoke_share(db: Session, *, share_id: int, library_id: int) -> ShareDTO:
    """撤销一条链接。幂等：已经撤过的再撤一次不报错，也不改撤销时间。

    `library_id` 是归属校验：不是这个库的就当不存在（不区分"没有"和
    "不是你的"，和 `app/pages/library` 的 `_require_library` 同一套）。
    """
    row = db.scalar(select(Share).where(Share.id == share_id, Share.library_id == library_id))
    if row is None:
        raise ShareNotFound(f"分享不存在：{share_id}")
    if row.revoked_at is None:
        row.revoked_at = _utcnow()
        db.flush()
    return _to_dto(row, work_count=_count_works(db, row.id))


# ── 读 ───────────────────────────────────────────────────────────────────


def _count_works(db: Session, share_id: int) -> int:
    stmt = select(func.count()).select_from(ShareWork).where(ShareWork.share_id == share_id)
    return db.scalar(stmt) or 0


def find_share_by_token(db: Session, token: str) -> ShareDTO | None:
    """按用户出示的明文令牌找回这条分享。找不到/已撤销一律返回 `None`。

    **不抛异常、也不区分"没有这条"和"撤了"**：公开页对这两种情况必须给出
    一模一样的回答，否则任何人都能拿一堆令牌来探测"哪些曾经存在过"。

    查法和 `domain/accounts` 的 api_token 一样：按明文前缀定位行，再用
    `verify_token` 比哈希。前缀只暴露 256 位里的约 48 位（见
    `caps/authn.new_token` 的 docstring）。
    """
    if not token:
        return None
    rows = db.scalars(select(Share).where(Share.token_prefix == lookup_prefix_of(token))).all()
    for row in rows:
        if verify_token(token, row.token_hash) and row.revoked_at is None:
            return _to_dto(row, work_count=_count_works(db, row.id))
    return None


def list_share_work_ids(db: Session, share_id: int) -> list[int]:
    """这条分享覆盖哪几篇，按入库顺序（= 铸造时调用方给的顺序）。"""
    stmt = select(ShareWork.work_id).where(ShareWork.share_id == share_id).order_by(ShareWork.id)
    return list(db.scalars(stmt).all())


def list_shares(db: Session, *, library_id: int, active_only: bool = True) -> list[ShareDTO]:
    """这个库里的分享链接，新的在前。

    给"管理已发出的链接"那个列表用。**列表里没有链接本身**（拿不回明文），
    只有"建于什么时候、覆盖几篇、给不给附件/笔记"加一个撤销按钮。
    """
    stmt = select(Share).where(Share.library_id == library_id)
    if active_only:
        stmt = stmt.where(Share.revoked_at.is_(None))
    rows = db.scalars(stmt.order_by(Share.id.desc())).all()
    if not rows:
        return []
    counts = dict(
        db.execute(
            select(ShareWork.share_id, func.count())
            .where(ShareWork.share_id.in_([r.id for r in rows]))
            .group_by(ShareWork.share_id)
        ).all()
    )
    return [_to_dto(r, work_count=counts.get(r.id, 0)) for r in rows]
