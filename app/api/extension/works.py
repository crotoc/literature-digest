"""app/api/extension/works — 加入文献库 + 查重。

和 `fulltext.py` 同一条纪律：这里只做认证、转发给 feature/domain、翻译成
JSON，不碰 SQL，不写业务分支。

**查重顺序是标题+年份 → DOI → PMID**，不是只查 DOI——页面元数据抓取时 DOI
解析错误/缺失很常见（见 `extension/detectors.js` 的 DOI 正则，命中率不是
100%），标题+年份命中的概率更高也更先验证；DOI/PMID 是更强的信号，但只有
在页面确实带出来的时候才能用。三段依次试，命中第一个就返回。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_api_account
from app.shell.deps import db
from app.shell.liburl import library_path
from caps.bibformats import Person
from domain.ai_reviews import list_sections
from domain.attachments import list_attachments_for_work
from domain.libraries import LibraryDTO, default_library_for_account
from domain.works import (
    WorkDTO,
    add_identifier,
    compute_title_year_key,
    create_work,
    find_by_identifier,
    find_candidates_by_title_year_key,
)
from infra.db import bind_library

router = APIRouter(tags=["extension-works"])

#: 页面检测给出的 item_type 只有这三种（见 `extension/detectors.js`），
#: 映到 `caps/bibformats.ITEM_TYPES` 的实际取值。认不出的一律当网页。
_ITEM_TYPE_MAP = {
    "journalArticle": "journal_article",
    "book": "book",
    "webpage": "webpage",
}


class AddWorkPayload(BaseModel):
    """页面检测出的元数据。字段形状对齐 `extension/detectors.js` 的
    `detectFromDocument()` 输出（itemType/title/creators/date/...）。"""

    item_type: str = "webpage"
    title: str | None = None
    authors: list[str] = []
    year: int | None = None
    container_title: str | None = None
    abstract: str | None = None
    doi: str | None = None
    pmid: str | None = None
    url: str | None = None


class WorkSummary(BaseModel):
    work_id: int
    title: str | None
    year: int | None
    #: 面板"在文献库中查看"/"AI 聊天"按钮直接用这两个 URL 打开，不用自己猜
    #: slug 怎么拼（`library_path()` 返回的才是真实 slug，服务端拼一次比
    #: 扩展侧猜一个占位 slug 更干净，且更好看）。
    library_url: str
    chat_url: str
    #: popup 用来给"下载全文"/"AI 总结"两个按钮打绿勾——和"加入文献库"
    #: 判断"在不在库里"同一个思路：服务端查一次现成状态，扩展侧不用自己
    #: 猜或者每次都重新触发一遍动作。
    has_main_pdf: bool
    has_ai_review: bool
    #: 有主 PDF 才有值——popup 点"下载全文"直接开这个新 tab 看文件本身，
    #: 不用先跳回文献库页面（那边还要再找一下这篇、再点附件）。走的是现成
    #: 的页面路由（cookie 会话鉴权，扩展侧用 `openServerPath` 打开，浏览器
    #: 本来就带着登录态），不是新开一条扩展专属的文件服务接口。
    main_pdf_view_url: str | None = None


class AddWorkResponse(BaseModel):
    work_id: int
    created: bool
    library_url: str
    chat_url: str
    #: `created=False`（"已经在库里"那条分支）时这篇可能早就有主 PDF/点评
    #: 过了——popup 用这两个字段直接定住按钮的绿勾状态，不用再多发一趟
    #: `/library/state`。新建的那条分支永远是 False/False（刚创建，不可能
    #: 有）。
    has_main_pdf: bool
    has_ai_review: bool
    main_pdf_view_url: str | None = None


def _work_summary(session: Session, work: WorkDTO, library: LibraryDTO) -> WorkSummary:
    base = library_path(library)
    # `work_id=` 查询参数 → `app/pages/library/state.py` 的 `only_work_id`
    # （`features/library_browse._restrict_to_one_work`）：**精确筛到这一篇**，
    # 不是文本搜索（之前错写成 `?q=<标题>`，既不是真实参数名`query`，也只是
    # 模糊匹配，标题带特殊字符/重名时筛不准——人工验收时发现的真实 bug）。
    main_attachment = next(
        (a for a in list_attachments_for_work(session, work.id) if a.role == "main"), None
    )
    return WorkSummary(
        work_id=work.id, title=work.title, year=work.year,
        library_url=f"{base}?work_id={work.id}", chat_url=f"{base}works/{work.id}/chat",
        has_main_pdf=main_attachment is not None,
        has_ai_review=bool(list_sections(session, work_id=work.id)),
        main_pdf_view_url=(
            f"{base}works/{work.id}/attachments/{main_attachment.id}/view"
            if main_attachment is not None else None
        ),
    )


def _find_existing(session: Session, *, library_id: int, payload: AddWorkPayload | LibraryStateQuery) -> WorkDTO | None:
    # 有些页面既抓不到标题也抓不到年份：那就只按标识符找
    has_title_or_year = bool((payload.title or "").strip()) or payload.year is not None
    title_year_key = compute_title_year_key(payload.title, payload.year) if has_title_or_year else ""
    if title_year_key:
        candidates = find_candidates_by_title_year_key(session, library_id=library_id, title_year_key=title_year_key)
        if candidates:
            return candidates[0]
    if payload.doi:
        work = find_by_identifier(session, library_id=library_id, scheme="doi", value=payload.doi)
        if work is not None:
            return work
    if payload.pmid:
        work = find_by_identifier(session, library_id=library_id, scheme="pmid", value=payload.pmid)
        if work is not None:
            return work
    return None


@router.post("/library/add")
async def library_add(
    payload: AddWorkPayload,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> AddWorkResponse:
    """把当前页面检测出的文章加入文献库。已经在库里就直接返回那条，不建重复。"""
    library = default_library_for_account(session, auth["account_id"])
    bind_library(session, library.id)
    existing = _find_existing(session, library_id=library.id, payload=payload)
    if existing is not None:
        summary = _work_summary(session, existing, library)
        return AddWorkResponse(
            work_id=existing.id, created=False, library_url=summary.library_url, chat_url=summary.chat_url,
            has_main_pdf=summary.has_main_pdf, has_ai_review=summary.has_ai_review,
            main_pdf_view_url=summary.main_pdf_view_url,
        )

    item_type = _ITEM_TYPE_MAP.get(payload.item_type, "webpage")
    work = create_work(
        session,
        library_id=library.id,
        item_type=item_type,
        title=payload.title,
        authors=[Person(literal=name) for name in payload.authors if name],
        year=payload.year,
        container_title=payload.container_title,
        abstract=payload.abstract,
    )
    if payload.doi:
        add_identifier(session, library_id=library.id, work_id=work.id, scheme="doi", value=payload.doi)
    if payload.pmid:
        add_identifier(session, library_id=library.id, work_id=work.id, scheme="pmid", value=payload.pmid)
    session.commit()
    summary = _work_summary(session, work, library)
    return AddWorkResponse(
        work_id=work.id, created=True, library_url=summary.library_url, chat_url=summary.chat_url,
        has_main_pdf=summary.has_main_pdf, has_ai_review=summary.has_ai_review,
        main_pdf_view_url=summary.main_pdf_view_url,
    )


class LibraryStateQuery(BaseModel):
    title: str | None = None
    year: int | None = None
    doi: str | None = None
    pmid: str | None = None


class LibraryStateResponse(BaseModel):
    in_library: bool
    work: WorkSummary | None = None


@router.get("/library/state")
async def library_state(
    title: str | None = None,
    year: int | None = None,
    doi: str | None = None,
    pmid: str | None = None,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> LibraryStateResponse:
    """查当前页面是否已经在库里。顺序：标题+年份 → DOI → PMID，见文件头注释。"""
    library = default_library_for_account(session, auth["account_id"])
    bind_library(session, library.id)
    query = LibraryStateQuery(title=title, year=year, doi=doi, pmid=pmid)
    work = _find_existing(session, library_id=library.id, payload=query)
    if work is None:
        return LibraryStateResponse(in_library=False)
    return LibraryStateResponse(in_library=True, work=_work_summary(session, work, library))


__all__ = ["router"]
