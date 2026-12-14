"""单篇文献：收藏、复制一份、软删/恢复、笔记、元数据编辑、从 DOI/PMID 补全、AI 点评。

都是"对这一篇做一件事"，做完 303 回原来那一屏（`state`）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import RedirectResponse

from app.pages.library.guards import (
    _require_library,
    _require_work_in_library,
)
from app.pages.library.state import (
    ListState,
    _back_to_list,
    _back_to_list_with_error,
    _back_to_list_with_notice,
    list_state,
)
from app.shell.deps import (
    ai_llm_resolve,
    ai_llm_transport,
    current_account,
    db,
    metadata_lookup_resolve,
    metadata_lookup_transport,
)
from caps.bibformats import ITEM_TYPES, Person
from domain.accounts import AccountDTO
from domain.ai_reviews import SectionNotFound, delete_section, get_section, save_section_body
from domain.works import (
    add_identifier,
    list_identifiers,
    remove_identifier,
    set_work_starred,
)
from features.ai_enrichment import (
    NO_AI_PROFILE_ERROR,
    AiEnrichmentError,
    default_ai_profile_id,
    review_work,
    tag_work,
)
from features.annotating import set_work_note, update_metadata
from features.metadata_lookup import REFRESH_SOURCES, MetadataLookupFailed, refresh_work_metadata
from features.organizing import (
    DUPLICATE_SCOPE_NOTE,
    bulk_restore,
    bulk_soft_delete,
    duplicate_one_work,
)

router = APIRouter()


@router.post("/l/{slug_and_id}/works/{work_id}/duplicate")
def duplicate_work_route(
    slug_and_id: str,
    work_id: int,
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """复制一份（Paperpile 的 Make a copy）。

    编排（"连标签和文件夹一起复制"、复制了什么没复制什么）在
    `features/organizing.duplicate_one_work` 里，**工具栏的批量复制走的是同一个
    函数**——两个入口各写一份的话，哪天改了复制范围只会改到其中一个。
    这条路由只剩归属校验 + 转发 + 提示文案。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)

    duplicate_one_work(session, library_id=library_id, work_id=work_id)

    return _back_to_list_with_notice(
        slug_and_id, state, notice=f"已复制一份（{DUPLICATE_SCOPE_NOTE}）"
    )


@router.post("/l/{slug_and_id}/works/{work_id}/star")
def star_work_route(
    slug_and_id: str,
    work_id: int,
    starred: bool = Form(...),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """收藏/取消收藏。

    `starred` 是**目标状态**，不是"切换"——理由见 `domain.works.set_work_starred`
    的 docstring（页面上那颗星是从一屏可能已经过期的 HTML 上点的）。

    收藏在侧栏上是一个入口，在实现上是 `features/library_browse` 的
    `starred`/`not_starred` 二元分面，所以这条路由之外**没有任何筛选/计数代码**
    是为它写的：`ListState` 的 `facet` 字段、`hidden_state()` 宏、
    `resolve_selection`、`count_facets` 全都原样复用。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)
    set_work_starred(session, work_id, starred=starred)
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/works/{work_id}/delete")
def delete_work(
    slug_and_id: str,
    work_id: int,
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    bulk_soft_delete(session, account_id=account.id, library_id=library_id, work_ids=[work_id])
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/works/{work_id}/restore")
def restore_work_route(
    slug_and_id: str,
    work_id: int,
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    bulk_restore(session, account_id=account.id, library_id=library_id, work_ids=[work_id])
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/works/{work_id}/note")
def save_note_route(
    slug_and_id: str,
    work_id: int,
    content: str = Form(""),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)
    # 空白内容按"删这条笔记"处理——domain.notes.set_note 自己的语义是
    # content=None 即删除；这里把"用户把文本框清空再保存"自然映射过去，
    # 不需要单独一个"删除笔记"按钮。
    set_work_note(session, library_id=library_id, work_id=work_id, content=content.strip() or None)
    return _back_to_list(slug_and_id, state)


def _parse_int_field(text: str, *, field_name: str) -> int | None:
    text = text.strip()
    if not text:
        return None
    if not text.isdigit():
        raise HTTPException(status_code=400, detail=f"{field_name}必须是数字")
    return int(text)


def _parse_authors(text: str) -> list[Person]:
    """编辑表单里一个作者一行，`"姓, 名"` 格式；没有逗号就整行当
    `literal`（机构作者/没拆开姓名的情况）。空行跳过。这是
    `domain.works.update_work` 早就支持、但此前编辑表单没有暴露的
    `authors` 字段这次接上时的最小解析规则——不是新后端能力，只是页面层
    第一次认真对待这个字段。
    """
    people: list[Person] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if "," in line:
            family, _, given = line.partition(",")
            people.append(Person(family=family.strip() or None, given=given.strip() or None, literal=None))
        else:
            people.append(Person(family=None, given=None, literal=line))
    return people


def _sync_website_identifier(session, *, library_id: int, work_id: int, website_url: str) -> None:
    """编辑表单新增的"网站链接"字段对应 `identifier(scheme="url")`——
    `domain.works.add_identifier` 本来就不限制 scheme，只是此前没有页面
    写过这个字段。一篇文献只保留一个 url 标识符，改了是删旧换新，不是
    追加；传空字符串等于清空。
    """
    existing = next((i for i in list_identifiers(session, work_id) if i.scheme == "url"), None)
    if not website_url:
        if existing is not None:
            remove_identifier(session, existing.id)
        return
    if existing is not None and existing.value == website_url:
        return
    if existing is not None:
        remove_identifier(session, existing.id)
    add_identifier(session, library_id=library_id, work_id=work_id, scheme="url", value=website_url)


@router.post("/l/{slug_and_id}/works/{work_id}/edit")
def edit_metadata_route(
    slug_and_id: str,
    work_id: int,
    item_type: str = Form(""),
    title: str = Form(""),
    authors: str = Form(""),
    year: str = Form(""),
    month: str = Form(""),
    day: str = Form(""),
    container_title: str = Form(""),
    container_title_full: str = Form(""),
    volume: str = Form(""),
    issue: str = Form(""),
    pages: str = Form(""),
    publisher: str = Form(""),
    abstract: str = Form(""),
    language: str = Form(""),
    note: str = Form(""),
    accessed_date: str = Form(""),
    website_url: str = Form(""),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)

    item_type_value = item_type.strip() or None
    if item_type_value is not None and item_type_value not in ITEM_TYPES:
        raise HTTPException(status_code=400, detail="不认识的文献类型")

    year_value = _parse_int_field(year, field_name="年份")
    month_value = _parse_int_field(month, field_name="月份")
    day_value = _parse_int_field(day, field_name="日期")

    # update_metadata 用 _UNSET 哨兵区分"没传"和"传了 None"——这个表单
    # 永远一次性传全部字段（哪怕没变），就不需要先比对旧值再决定传不传，
    # 代价是每次保存都等价于"全量覆盖这些字段"，比"只传真正变了的字段"
    # 简单，够用。这是把 `update_metadata` 早就支持、此前页面层只暴露了
    # 四个字段的能力接满（见本页顶部 E7 布局重构的说明），不是新增后端。
    # item_type 在 domain.works.update_work 里是必填枚举——传了就必须是
    # ITEM_TYPES 之一，不接受拿 None 去"清空"它（和 title/abstract 等可以
    # 清空成 None 的标量字段不是同一种语义）。表单没选就不传这个 kwarg，
    # 让它继续吃 `update_metadata` 的 `_UNSET` 默认值（=不改）。
    extra_kwargs: dict[str, Any] = {}
    if item_type_value is not None:
        extra_kwargs["item_type"] = item_type_value

    update_metadata(
        session,
        library_id=library_id,
        work_id=work_id,
        title=title.strip() or None,
        authors=_parse_authors(authors),
        year=year_value,
        month=month_value,
        day=day_value,
        container_title=container_title.strip() or None,
        container_title_full=container_title_full.strip() or None,
        volume=volume.strip() or None,
        issue=issue.strip() or None,
        pages=pages.strip() or None,
        publisher=publisher.strip() or None,
        abstract=abstract.strip() or None,
        language=language.strip() or None,
        note=note.strip() or None,
        accessed_date=accessed_date.strip() or None,
        **extra_kwargs,
    )
    _sync_website_identifier(session, library_id=library_id, work_id=work_id, website_url=website_url.strip())
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/works/{work_id}/refresh-metadata")
def refresh_metadata_route(
    slug_and_id: str,
    work_id: int,
    source: str = Form(...),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    transport=Depends(metadata_lookup_transport),
    resolve=Depends(metadata_lookup_resolve),
):
    """计划「⑤ 单篇操作」之外的一块——`features.metadata_lookup` 在扒旧
    功能清单时没有被单独列出来，但它早就完整可用（查 Crossref/PubMed 按
    DOI/PMID 补全空字段），只是一直没有页面调它。接口和 `edit_metadata_route`
    一样走表单 + 重定向回列表（规避清单 #5：一条路由，不拆 API+form）。

    `source` 不在 `SOURCES` 里、或这条 work 既没有现成标识符又没有显式
    传 identifier（这条路由不开放显式传——没有标识符就先用编辑表单把
    DOI/PMID 填进去）时，`refresh_work_metadata` 抛 `ValueError`，原样转
    成错误提示；外部请求失败（网络/5xx/限流）抛 `MetadataLookupFailed`，
    `error.message` 转成提示。两种异常都不是 500——都是"这次没查到"而不是
    页面本身坏了。

    `refresh_work_metadata` 查到来源但没有可填的新字段、或该来源压根没有
    这条记录时都是静默返回原样的 work（`LookupOutcome` 的"没查到"不算
    异常），这里用 `after == before`（dataclass 值相等）判断，给一条"没有
    查到可补充的新字段"的提示，不让用户以为是页面没反应。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    before = _require_work_in_library(session, library_id, work_id)

    if source not in REFRESH_SOURCES:
        return _back_to_list_with_error(
            slug_and_id,
            state,
            error=f"不认识的来源：{source!r}",
        )

    try:
        after = refresh_work_metadata(
            session,
            account_id=account.id,
            library_id=library_id,
            work_id=work_id,
            source=source,
            transport=transport,
            resolve=resolve,
        )
    except ValueError as error:
        return _back_to_list_with_error(
            slug_and_id, state, error=str(error)
        )
    except MetadataLookupFailed as error:
        return _back_to_list_with_error(
            slug_and_id, state, error=error.message
        )

    if after == before:
        return _back_to_list_with_error(
            slug_and_id,
            state,
            error="没有查到可补充的新字段（来源无记录，或已有字段已经齐了）",
        )
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/works/{work_id}/ai-assess")
def ai_assess_work_route(
    slug_and_id: str,
    work_id: int,
    overwrite_edited: bool = Form(False),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    transport=Depends(ai_llm_transport),
    resolve=Depends(ai_llm_resolve),
):
    """按账号在设置页选中的那几个模板点评这一篇：**一次请求**写出全部小节。

    `review_work` 内部已经会核对 `work_id` 真的属于传入的 `library_id`
    （不属于就抛 `ValueError`，被下面接住），和 `add_tag_route`/
    `remove_tag_route` 不额外调 `_require_work_in_library` 是同一个理由——
    不需要在页面层重复一次查询。

    `overwrite_edited` 默认 False：手改过的小节不会被这一下盖掉（卡片上那个
    复选框勾了才覆盖）。跳过了哪几节要**说出来**，不然用户看到有一节没变会
    以为点评坏了。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)

    connection_id = default_ai_profile_id(session, account_id=account.id)
    if connection_id is None:
        return _back_to_list_with_error(
            slug_and_id, state, error=NO_AI_PROFILE_ERROR
        )

    try:
        result = review_work(
            session, account_id=account.id, library_id=library_id, work_id=work_id,
            connection_id=connection_id, overwrite_edited=overwrite_edited,
            transport=transport, resolve=resolve,
        )
    except (ValueError, AiEnrichmentError) as error_detail:
        return _back_to_list_with_error(
            slug_and_id, state, error=str(error_detail)
        )

    notes = [f"点评完了，{len(result.sections)} 节"]
    if result.skipped_headings:
        notes.append(
            "跳过手动改过的：" + "、".join(result.skipped_headings) + "（要覆盖就勾上那个复选框）"
        )
    if result.missing_headings:
        notes.append("模型没给：" + "、".join(result.missing_headings))
    return _back_to_list_with_notice(slug_and_id, state, notice="；".join(notes))


@router.post("/l/{slug_and_id}/works/{work_id}/ai-tag")
def ai_tag_work_route(
    slug_and_id: str,
    work_id: int,
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    transport=Depends(ai_llm_transport),
    resolve=Depends(ai_llm_resolve),
):
    """按账号在设置页选中的那几个**标签模板**给这一篇打标签：**一次请求**综合
    全部角度，只出一份合并后的标签列表。

    和 `ai_assess_work_route`（AI 点评）是**两个独立按钮**，互不影响——
    `tag_work` 内部已经会核对 `work_id` 真的属于传入的 `library_id`，理由
    同上面那条。没有 `overwrite_edited` 这个参数：打标签不产出"小节"，没有
    "手改过要不要覆盖"这件事。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)

    connection_id = default_ai_profile_id(session, account_id=account.id)
    if connection_id is None:
        return _back_to_list_with_error(
            slug_and_id, state, error=NO_AI_PROFILE_ERROR
        )

    try:
        result = tag_work(
            session, account_id=account.id, library_id=library_id, work_id=work_id,
            connection_id=connection_id, transport=transport, resolve=resolve,
        )
    except (ValueError, AiEnrichmentError) as error_detail:
        return _back_to_list_with_error(
            slug_and_id, state, error=str(error_detail)
        )

    if result.tags:
        notice = "打完标签：" + "、".join(result.tags)
    else:
        notice = "打完了，这次没有新标签"
    return _back_to_list_with_notice(slug_and_id, state, notice=notice)


@router.post("/l/{slug_and_id}/works/{work_id}/ai-sections/{section_id}/save")
def save_ai_section_route(
    slug_and_id: str,
    work_id: int,
    section_id: int,
    body: str = Form(""),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """保存用户手改的一节。

    归属校验**必须两道**：这一篇是不是你库里的（`_require_work_in_library`），
    以及这一节是不是这一篇的。只查第一道的话，改一个别人的 section_id 就能把
    字写进别人的文献里——`section_id` 是从页面上来的，不可信。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)

    try:
        section = get_section(session, section_id)
    except SectionNotFound:
        raise HTTPException(status_code=404, detail="没有这一节") from None
    if section.work_id != work_id:
        raise HTTPException(status_code=404, detail="没有这一节")

    save_section_body(session, section_id, body=body)
    session.commit()
    return _back_to_list_with_notice(
        slug_and_id, state, notice=f"「{section.heading}」存好了"
    )


@router.post("/l/{slug_and_id}/works/{work_id}/ai-sections/{section_id}/delete")
def delete_ai_section_route(
    slug_and_id: str,
    work_id: int,
    section_id: int,
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """删掉一节。主要是给"模板删了之后留下的孤立小节"用的——那些节不会再被
    重新点评覆盖，只能手动清掉。归属校验同上两道。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)

    try:
        section = get_section(session, section_id)
    except SectionNotFound:
        raise HTTPException(status_code=404, detail="没有这一节") from None
    if section.work_id != work_id:
        raise HTTPException(status_code=404, detail="没有这一节")

    delete_section(session, section_id)
    session.commit()
    return _back_to_list_with_notice(slug_and_id, state, notice=f"「{section.heading}」删了")
