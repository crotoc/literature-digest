"""单篇文献的「AI 聊文献」页面：历史会话/当前会话/新建会话 + 发消息。

和 `routes_works.py` 的单篇 AI 操作（点评/打标签）不一样的地方：那两个做完
303 回文献列表那一屏（`state: ListState`）；这里做完回的是同一个聊天会话
（带 `thread_id`），不接 `ListState` 机制——聊天不是"对列表里一篇做一件事
然后回去"，是一个有自己历史/会话概念的独立视图。

**同一个 `GET` 有两种响应形态**，由 `?panel=1` 区分：不带它是整页
（`chat.html`，直接访问这个 URL/没开 JS 时落地的样子）；带它只回两栏面板
本身（`_chat_panel.html`，不套页面外壳）。库内卡片的 💬 入口默认用 JS 把
这个变体塞进一个从右边滑出的抽屉——聊天不用离开文献库列表；没有 JS 就
是普通链接，整页跳到前一种形态。两种形态背后是同一份 context、同一份
`_chat_panel.html`，不是两个要对齐的住处。

本模块组合了两个 feature（`features.pdf_index` 建索引 + `features.ai_chat`
问答），这是 app 层的职责——features 之间禁止互相 import（lint 规则 4 没有
例外），和 `app/worker/registry._run_bulk_fulltext` 同一个理由。

**配置/LLM 错误不是 500，也不是一次性的页面通知**：直接存成一条
`role="system"` 的消息，进了这篇文献这个会话的历史——比一条看完就消失的
横幅更有用（用户事后回来看这个会话，还能看到"当时为什么没回答"）。

**没有主 PDF 不是整个挡掉，是退回标题/作者/期刊/摘要**：`app.shell.work_chat.ensure_indexed`
返回的 `has_full_text` 决定 `features.ai_chat.ask()` 要不要额外走全文检索，
但 `work_chat.work_context` 这份结构化元信息（`domain.works` 里已经确认过的数据，
不是从 PDF 正文猜的）两种情况下都会发给 `ask()`——有没有全文索引只影响
"要不要再加检索材料"，不影响"元信息给不给"。面板上有一句话标出当前走的
是哪种材料，不让用户猜。

面板上的「重建索引」按钮（`/chat/reindex`）做完带一个结果代码跳回聊天页，
文字在 `_REINDEX_NOTICES`，URL 里不放自由文本。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.bot.config import mirror_target
from app.pages.library.guards import _require_library, _require_work_in_library
from app.shell.chat_rooms import drop_room_for_thread, ensure_room, rename_for_thread, sync_turn
from app.shell.deps import ai_llm_resolve, ai_llm_transport, blob_store, current_account, db
from app.shell.templating import templates
from app.shell.work_chat import chat_turn, ensure_indexed
from caps.blobstore import BlobStoreError
from caps.pdftext import PdfTextError
from domain.accounts import AccountDTO
from domain.ai_control import enable_telegram, get_room, post_agent_message
from domain.attachments import list_attachments_for_work
from domain.chat_threads import (
    ChatThreadDTO,
    ChatThreadNotFound,
    create_thread,
    delete_thread,
    get_thread,
    list_messages,
    list_threads_for_work,
    rename_thread,
)
from domain.pdf_chunks import list_chunks_for_work
from features.pdf_index import find_main_pdf_for_index, index_attachment, index_is_stale

router = APIRouter()


def _chat_url(slug_and_id: str, work_id: int, *, thread_id: int | None = None) -> str:
    url = f"/l/{slug_and_id}/works/{work_id}/chat"
    return f"{url}?thread_id={thread_id}" if thread_id is not None else url


def _thread_label(session, thread: ChatThreadDTO) -> str:
    """会话列表里显示的那一行字。用户改过名（`ChatThread.title`）就显示
    那个；没改过就取第一条用户消息的截断——这是原来唯一的来源，改名只是
    加了一层"用户可以覆盖它"，不是换掉它。
    """
    if thread.title:
        return thread.title
    for message in list_messages(session, thread.id):
        if message.role == "user":
            text = message.content.strip()
            return text[:40] + ("…" if len(text) > 40 else "")
    return "新会话"


#: `caps.pdftext._SECTION_HEADING_PATTERNS` 认得出的 canonical 名字 → 给人看
#: 的中文标签。只在这一处住，章节名字本身的权威定义在 `caps/pdftext`，这里
#: 纯展示，认不出的（理论上不会出现，除非以后 `caps/pdftext` 加了新名字
#: 这里没跟上）就原样显示英文名字，不猜一个中文名字出来。
_SECTION_LABELS = {
    "abstract": "摘要", "introduction": "引言", "methods": "方法",
    "results": "结果", "results_and_discussion": "结果与讨论",
    "discussion": "讨论", "conclusion": "结论", "references": "参考文献",
    "acknowledgements": "致谢", "supplementary": "补充材料",
}


def _chunk_summary(session, work_id: int) -> dict:
    """给面板上"基于全文 PDF"旁边那个 ⓘ 悬浮表格用——这篇索引出来的块按
    章节分组，每组的块数和字符数（含相邻块的重叠部分，是"索引覆盖量"的
    粗略感觉，不是去重后的原文字数，不用来做任何判断，纯粹给用户一眼看出
    "这篇到底认出了多少结构"）。`None`（标题没识别出来的块，见 `caps/pdftext`
    的说明）固定排最后，不管它实际出现在文中多早。
    """
    chunks = list_chunks_for_work(session, work_id)
    order: list[str | None] = []
    stats: dict[str | None, dict] = {}
    for chunk in chunks:
        if chunk.section not in stats:
            order.append(chunk.section)
            stats[chunk.section] = {"count": 0, "chars": 0}
        stats[chunk.section]["count"] += 1
        stats[chunk.section]["chars"] += len(chunk.text)
    if None in stats:
        order.remove(None)
        order.append(None)
    sections = [
        {
            "label": _SECTION_LABELS.get(section, section) if section else "未识别",
            "count": stats[section]["count"],
            "chars": stats[section]["chars"],
        }
        for section in order
    ]
    return {"total_chunks": len(chunks), "pages": len({c.page for c in chunks}), "sections": sections}


#: 「重建索引」的结果代码 → 给用户看的话。
_REINDEX_NOTICES = {
    "ok": "索引已重建。",
    "empty": "这个 PDF 里抽不出文字（多半是扫描版或加密），没法建全文索引。",
    "no_main": "没有主 PDF：这篇还没有主附件。先下载或上传 PDF 并设为主附件。",
    "main_not_pdf": "没有主 PDF：当前的主附件不是 PDF。把 PDF 附件设为主附件再重建。",
    "not_pdf": "重建失败：主附件的内容不是有效的 PDF（可能下载到的是网页）。换一个 PDF 再试。",
    "missing": "重建失败：主 PDF 的文件读不到了。重新上传一次再试。",
}


def _missing_pdf_code(session, work_id: int) -> str | None:
    """没有可索引的主 PDF 时说明是哪一种；有就返回 `None`。"""
    if find_main_pdf_for_index(session, work_id) is not None:
        return None
    has_main = any(a.role == "main" for a in list_attachments_for_work(session, work_id))
    return "main_not_pdf" if has_main else "no_main"


def _index_problem(session, work_id: int, *, has_full_text: bool) -> str | None:
    """面板上要不要在索引状态旁边多说一句。"""
    if has_full_text:
        if index_is_stale(session, work_id):
            return "主 PDF 比索引新，但自动重建没成功，现在用的还是旧索引。"
        return None
    code = _missing_pdf_code(session, work_id)
    if code == "no_main":
        return "还没有主 PDF 附件。"
    if code == "main_not_pdf":
        return "主附件不是 PDF。"
    return "有主 PDF，但没能建出索引（扫描版没有文字，或文件损坏）。"


@router.get("/l/{slug_and_id}/works/{work_id}/chat", response_class=HTMLResponse)
def chat_view(
    slug_and_id: str,
    work_id: int,
    request: Request,
    thread_id: int | None = Query(None),
    panel: bool = Query(False),
    reindex: str | None = Query(None),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    store=Depends(blob_store),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    work = _require_work_in_library(session, library_id, work_id)

    has_full_text = ensure_indexed(session, work_id, store=store)
    chunk_summary = _chunk_summary(session, work_id) if has_full_text else None

    threads = list_threads_for_work(session, work_id=work_id, account_id=account.id)
    if thread_id is not None:
        try:
            active_thread = get_thread(session, thread_id, account_id=account.id)
        except ChatThreadNotFound:
            raise HTTPException(status_code=404, detail="会话不存在") from None
    else:
        active_thread = threads[0] if threads else None

    messages = list_messages(session, active_thread.id) if active_thread else []
    thread_labels = {t.id: _thread_label(session, t) for t in threads}

    # `?panel=1`：只回两栏面板本身，不套页面外壳。卡片的 💬 入口和页内切换
    # 会话/新建/删除都靠 JS fetch 这个变体再把结果塞进抽屉或原地换掉面板
    # （`base.html` 的 `__chatSwapPanel`）；没有它就是整页（`chat.html`），
    # 两条路径背后是同一个 context，模板也是同一份 `_chat_panel.html`。
    template_name = "library/_chat_panel.html" if panel else "library/chat.html"
    return templates.TemplateResponse(
        request,
        template_name,
        {
            "slug_and_id": slug_and_id,
            "work": work,
            "has_full_text": has_full_text,
            "chunk_summary": chunk_summary,
            "index_problem": _index_problem(session, work_id, has_full_text=has_full_text),
            "reindex_notice": _REINDEX_NOTICES.get(reindex),
            "threads": threads,
            "thread_labels": thread_labels,
            "active_thread": active_thread,
            "messages": messages,
            "telegram_handoff": _handoff_available(session, account.id),
        },
    )


@router.post("/l/{slug_and_id}/works/{work_id}/chat/reindex")
def reindex_work_route(
    slug_and_id: str,
    work_id: int,
    thread_id: int | None = Query(None),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    store=Depends(blob_store),
):
    """按当前主 PDF 重建这一篇的索引。没有可用的主 PDF 时旧索引会被清掉
    （`index_attachment` 的约定）；读文件失败则旧索引原样保留。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)

    missing = _missing_pdf_code(session, work_id)
    try:
        result = index_attachment(session, work_id, blob_store=store)
    except PdfTextError:
        code = "not_pdf"
    except BlobStoreError:
        code = "missing"
    else:
        code = missing or ("ok" if result.chunk_count else "empty")

    url = _chat_url(slug_and_id, work_id, thread_id=thread_id)
    separator = "&" if "?" in url else "?"
    return RedirectResponse(f"{url}{separator}reindex={code}", status_code=303)


def _handoff_available(session, account_id: int) -> bool:
    """能不能「转到 Telegram 继续聊」：开着命令机器人，且命令频道是开了话题的群（每场聊天要有自己的话题）。"""
    target = mirror_target(session, account_id)
    return target is not None and target.rooms


@router.post("/l/{slug_and_id}/works/{work_id}/chat/threads/{thread_id}/to-telegram")
def hand_off_to_telegram_route(
    slug_and_id: str,
    work_id: int,
    thread_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """把这场聊天转到「AI 控制」+ Telegram 继续：开一个 AI 控制会话绑定这个聊天会话，Telegram 那边
    自动建话题。之后两边同步（聊天记录本身仍是同一个会话，这里随时能回看）。幂等：已经转过就直接过去。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)
    try:
        thread = get_thread(session, thread_id, account_id=account.id)
    except ChatThreadNotFound:
        raise HTTPException(status_code=404, detail="会话不存在") from None
    if not _handoff_available(session, account.id):
        raise HTTPException(
            status_code=409, detail="先在设置页开启 Telegram 命令机器人，并选一个开了话题的群作为命令频道。")
    earlier = list_messages(session, thread.id)
    label = _thread_label(session, thread)
    room = ensure_room(session, account.id, thread, label, earlier)
    if get_room(session, account_id=account.id, room_id=room.id).telegram_state in ("off", "closed"):
        enable_telegram(session, account_id=account.id, room_id=room.id)
        post_agent_message(
            session, account_id=account.id, room_id=room.id, mirror=True,
            text=f"💬 已从文献库转到这里继续：《{label}》\n"
                 "此前的聊天记录在文献库那一篇的聊天面板里（和这里是同一份）；直接发问，"
                 "发「聊完了」结束并把摘要写进这篇的备注。")
        session.commit()
    return RedirectResponse(f"/ai?room={room.id}", status_code=303)


@router.post("/l/{slug_and_id}/works/{work_id}/chat/threads")
def create_chat_thread_route(
    slug_and_id: str,
    work_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)

    thread = create_thread(session, work_id=work_id, account_id=account.id)
    return RedirectResponse(_chat_url(slug_and_id, work_id, thread_id=thread.id), status_code=303)


@router.post("/l/{slug_and_id}/works/{work_id}/chat/threads/{thread_id}/messages")
def post_chat_message_route(
    slug_and_id: str,
    work_id: int,
    thread_id: int,
    request: Request,
    question: str = Form(...),
    partial: bool = Query(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    store=Depends(blob_store),
    transport=Depends(ai_llm_transport),
    resolve=Depends(ai_llm_resolve),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    work = _require_work_in_library(session, library_id, work_id)
    try:
        thread = get_thread(session, thread_id, account_id=account.id)
    except ChatThreadNotFound:
        raise HTTPException(status_code=404, detail="会话不存在") from None

    new_messages = chat_turn(
        session, account.id, work, thread, question, store=store, transport=transport, resolve=resolve
    )
    # 同一段聊天的另一个窗口（AI 控制/Telegram）要看得到面板里说的话
    sync_turn(session, account.id, thread, _thread_label(session, thread), new_messages)

    if partial:
        return templates.TemplateResponse(request, "library/_chat_turn.html", {"messages": new_messages})
    return RedirectResponse(_chat_url(slug_and_id, work_id, thread_id=thread_id), status_code=303)


@router.post("/l/{slug_and_id}/works/{work_id}/chat/threads/{thread_id}/rename")
def rename_chat_thread_route(
    slug_and_id: str,
    work_id: int,
    thread_id: int,
    title: str = Form(...),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)
    try:
        renamed = rename_thread(session, thread_id, account_id=account.id, title=title)
    except ChatThreadNotFound:
        raise HTTPException(status_code=404, detail="会话不存在") from None
    rename_for_thread(session, account.id, thread_id, _thread_label(session, renamed))

    return RedirectResponse(_chat_url(slug_and_id, work_id, thread_id=thread_id), status_code=303)


@router.post("/l/{slug_and_id}/works/{work_id}/chat/threads/{thread_id}/delete")
def delete_chat_thread_route(
    slug_and_id: str,
    work_id: int,
    thread_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)
    try:
        get_thread(session, thread_id, account_id=account.id)
    except ChatThreadNotFound:
        raise HTTPException(status_code=404, detail="会话不存在") from None
    try:
        drop_room_for_thread(session, account.id, thread_id)   # 其他窗口一起删；Telegram 删不掉就整个不删
    except Exception as exc:  # noqa: BLE001 — 没权限/目的地没了等；原话给用户看
        raise HTTPException(
            status_code=502, detail=f"Telegram 里的话题没删掉：{exc}。聊天先保留，处理后再删。") from None
    delete_thread(session, thread_id, account_id=account.id)

    return RedirectResponse(_chat_url(slug_and_id, work_id), status_code=303)
