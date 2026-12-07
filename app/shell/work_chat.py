"""「对一篇文献发一轮聊天」的 app 层编排——网页聊天页和 `exe` 的 `chat` 命令**共用**。

为什么在 app/shell：这段要同时组合 `features.pdf_index`（建索引）、
`features.ai_enrichment`（解析 AI 连接）、`features.ai_chat`（问答），features 之间
禁止互相 import，所以只能放 app 层；而网页路由（`app/pages/library`）和 REST
（`app/api/v1/exe.py`）是两个平级入口，谁也不该 import 谁，共用的东西住在 `app/shell`。
**「发一轮聊天要做哪几步」因此只有这一个住处**，两个入口各自只负责自己的输入输出形状。
"""

from __future__ import annotations

from caps.blobstore import BlobStoreError
from caps.pdftext import PdfTextError
from domain.chat_threads import ChatThreadDTO, append_message, list_messages
from domain.pdf_chunks import list_chunks_for_work
from features.ai_chat import AiChatError, ask
from features.ai_enrichment import NO_AI_PROFILE_ERROR, default_ai_profile_id, resolve_ai_profile
from features.pdf_index import find_main_pdf_for_index, index_attachment, index_is_stale


def ensure_indexed(session, work_id: int, *, store) -> bool:
    """这篇有没有索引过的全文。没索引过、或主 PDF 比索引新（`index_is_stale`），
    就（重新）索引一次。返回值是"这篇聊天该不该用全文检索"：`False` 不代表不能
    聊，代表要退回标题/摘要。

    主 PDF 读不出来（不是 PDF / 文件丢了）不抛：有旧索引就接着用，没有就退回
    元信息——面板上会写明原因。
    """
    indexed = bool(list_chunks_for_work(session, work_id))
    if indexed and not index_is_stale(session, work_id):
        return True
    if find_main_pdf_for_index(session, work_id) is None:
        return indexed
    try:
        result = index_attachment(session, work_id, blob_store=store)
    except (PdfTextError, BlobStoreError):
        return indexed
    return result.chunk_count > 0


def work_context(work) -> str | None:
    """发给 `ask()` 的文献元信息——标题/作者/期刊/年份/摘要，都是 `domain.works`
    里已经确认过的结构化数据，不是从 PDF 正文猜的。标题都没有就是 `None`。"""
    if not work.title:
        return None
    lines = [f"标题：{work.title}"]
    authors = ", ".join(
        person.literal or " ".join(filter(None, [person.given, person.family]))
        for person in work.authors
    )
    if authors:
        lines.append(f"作者：{authors}")
    if work.container_title:
        lines.append(f"期刊/出处：{work.container_title}")
    if work.year:
        lines.append(f"年份：{work.year}")
    if work.abstract:
        lines.append(f"摘要：{work.abstract}")
    return "\n".join(lines)


def chat_turn(
    session, account_id: int, work, thread: ChatThreadDTO, question: str, *, store, transport, resolve
) -> list:
    """发一轮：存用户消息 → 解析默认 AI 连接 → 问答 → 存回答。返回这一轮新增的
    消息（用户那条 + 助手/系统那条）。

    配置/LLM 错误**不抛**，存成一条 `role="system"` 消息（见 `routes_chat` 文件头的
    理由）——所以调用方永远能拿到「这一轮发生了什么」。`question` 空白则什么都不做、
    返回 `[]`。
    """
    question = question.strip()
    if not question:
        return []
    before = len(list_messages(session, thread.id))
    connection_id = default_ai_profile_id(session, account_id=account_id)
    if connection_id is None:
        append_message(session, thread.id, role="user", content=question)
        append_message(
            session, thread.id, role="system",
            content=f"没有配置 AI 连接，没法回答。{NO_AI_PROFILE_ERROR}",
        )
    else:
        provider, model, base_url, api_key = resolve_ai_profile(session, connection_id)
        has_full_text = ensure_indexed(session, work.id, store=store)
        try:
            ask(
                session, thread, question,
                provider=provider, model=model, base_url=base_url, api_key=api_key,
                has_full_text=has_full_text, work_context=work_context(work),
                transport=transport, resolve=resolve,
            )
        except AiChatError as exc:
            append_message(session, thread.id, role="system", content=str(exc))
    return list_messages(session, thread.id)[before:]
