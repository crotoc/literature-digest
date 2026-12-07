"""公开分享：把一条分享令牌翻译成"收件人到底能看到什么"。

组合 `domain/{shares,works,identifiers,attachments,notes,accounts}`，不开表。

**本模块是两个权限开关的唯一执行点。** 这条很重要，因为分享页是全站唯一
一个**不需要登录**的内容页：`include_files` / `include_notes` 必须在这里
落地成"查不查这张表"，而不是查出来之后交给模板去决定显不显示。模板里的
`{% if %}` 挡不住任何人——HTML 已经发出去了。

于是 `app/pages/shared` 那一层只做两件事：把令牌交给本模块、把拿回来的
DTO 渲染出去。它自己不碰 `domain.*`，也就没有机会漏掉一个开关。

本模块的函数全部接收调用方传入的 `Session`，自己不建 session、不 commit、
不 rollback——约定见 `domain/accounts/service.py` 的同一段说明。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from domain.accounts import AccountNotFound, get_account
from domain.attachments import AttachmentDTO, list_attachments_for_work
from domain.notes import list_notes_for_works
from domain.shares import ShareDTO, find_share_by_token, list_share_work_ids
from domain.works import IdentifierDTO, WorkDTO, list_identifiers, list_works
from infra.db import bind_library

#: 打包下载的总字节上限。
#:
#: ZIP 是**整个在内存里造完**再返回 `bytes` 的（`features/exporting`
#: 那边是 `BytesIO` + `getvalue()`）。挂在一个不需要登录的端点上，这就是
#: 一个内存放大器：`MAX_SHARE_WORKS` 允许 200 篇，每篇一份几十 MB 的 PDF
#: 就能让一次请求吃掉几个 GB。
#:
#: 超过上限不是拒绝给数据——那些附件收件人本来就能一个一个点开下载，
#: 只是不给"一次打一个包"这个便利。
MAX_ZIP_BYTES = 300 * 1024 * 1024


@dataclass(frozen=True)
class SharedWorkDTO:
    """一篇文献在公开页上的样子。

    `attachments` 和 `note` 是**已经按开关过滤过**的结果：开关关着时它们
    分别是空元组和空串，模板不需要（也不应该）再判一次。
    """

    work: WorkDTO
    identifiers: tuple[IdentifierDTO, ...]
    attachments: tuple[AttachmentDTO, ...]
    note: str


@dataclass(frozen=True)
class SharedViewDTO:
    share: ShareDTO
    #: 分享者的用户名。**刻意不是邮箱**——邮箱是账号的联系方式，不该因为
    #: 对方分享了一篇文献就交给任何拿到链接的人。
    owner_name: str
    works: tuple[SharedWorkDTO, ...]

    @property
    def is_empty(self) -> bool:
        return not self.works


def open_share(db: Session, token: str) -> SharedViewDTO | None:
    """令牌 → 收件人能看到的东西。令牌不存在/已撤销一律返回 `None`。

    **已经软删的文献不会出现在这里**：`list_works` 默认不含回收站里的。
    用户把一篇丢进回收站之后，它就该从所有已经发出去的链接上消失——
    "我删了它"和"我还在对外公开它"不能同时成立。

    标识符和附件是逐篇查的（N+1），和文献库页卡片同款。那边由分页兜着
    上限，这边由 `domain/shares.MAX_SHARE_WORKS` 兜着。笔记有批量版本，
    用批量的。
    """
    share = find_share_by_token(db, token)
    if share is None:
        return None
    bind_library(db, share.library_id)      # 链接本身就是授权；分享行在控制库，内容在那个文库库

    ordered_ids = list_share_work_ids(db, share.id)
    # 一次查回来，再按分享铸造时的顺序排——`list_works` 有自己的默认排序
    # （updated_at desc），而我们要的是用户当时在列表里看到的那个顺序。
    works_by_id = {
        w.id: w for w in list_works(db, library_id=share.library_id, work_ids=ordered_ids)
    }
    visible_ids = [wid for wid in ordered_ids if wid in works_by_id]

    notes_by_work = list_notes_for_works(db, visible_ids) if share.include_notes else {}

    items = []
    for work_id in visible_ids:
        note = notes_by_work.get(work_id)
        items.append(
            SharedWorkDTO(
                work=works_by_id[work_id],
                identifiers=tuple(list_identifiers(db, work_id)),
                attachments=(
                    tuple(list_attachments_for_work(db, work_id)) if share.include_files else ()
                ),
                note=(note.content if note is not None else ""),
            )
        )

    return SharedViewDTO(share=share, owner_name=_owner_name(db, share.account_id), works=tuple(items))


def attachment_in_share(
    db: Session, *, token: str, attachment_id: int
) -> tuple[ShareDTO, AttachmentDTO] | None:
    """这条链接允许取这个附件吗？不允许一律 `None`（不区分为什么）。

    四道闸，少一道都是漏洞：

    1. 令牌有效且没被撤销；
    2. `include_files` 是开的——**不能只在页面上不画下载链接就算数**，
       附件地址是可以被猜/被转发的；
    3. 这个附件属于这条链接覆盖的某一篇；
    4. 那一篇现在还在（没被软删）——走的是 `open_share` 同一套可见性，
       所以回收站里的文献连同它的附件一起消失。

    第 3、4 条复用 `open_share` 的结果而不是另写一遍查询：两份可见性判断
    必然会漂，而漂的那一头就是越权。
    """
    view = open_share(db, token)
    if view is None or not view.share.include_files:
        return None
    for item in view.works:
        for attachment in item.attachments:
            if attachment.id == attachment_id:
                return view.share, attachment
    return None


def _owner_name(db: Session, account_id: int) -> str:
    """分享者的显示名。账号没了就显示空串，不让公开页因此 500。"""
    try:
        return get_account(db, account_id).username
    except AccountNotFound:
        return ""


def zip_total_bytes(view: SharedViewDTO) -> int:
    """这条链接打包下载会有多大（只算附件；参考文献文本可以忽略不计）。

    用附件表里记的 `size`，不去真读字节——这个数就是为了在**造包之前**
    判断要不要造。
    """
    return sum(attachment.size for item in view.works for attachment in item.attachments)
