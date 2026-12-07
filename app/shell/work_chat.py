"""「对一篇文献发一轮聊天」的 app 层编排——网页聊天页和 `exe` 的 `chat` 命令**共用**。

为什么在 app/shell：这段要同时组合 `features.pdf_index`（建索引）、
`features.ai_enrichment`（解析 AI 连接）、`features.ai_chat`（问答），features 之间
禁止互相 import，所以只能放 app 层；而网页路由（`app/pages/library`）和 REST
（`app/api/v1/exe.py`）是两个平级入口，谁也不该 import 谁，共用的东西住在 `app/shell`。
**「发一轮聊天要做哪几步」因此只有这一个住处**，两个入口各自只负责自己的输入输出形状。

两种用法：`chat_turn`（同步，REST/机器人）和 `start_turn` + `generate_reply`
（网页面板：先存问题就返回，回答在后台生成）。两条路在调 LLM 之前都已经 commit，
等模型期间不持有 SQLite 写事务。

「正在生成」不单独存表：**会话最后一条是用户消息，且它够新（或本进程正在生成它）**。
服务中途重启时后台任务没了，超过 `PENDING_TIMEOUT` 就当中断处理，不会永远转圈。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from caps.blobstore import BlobStoreError
from caps.pdftext import PdfTextError
from domain.chat_threads import (
    ChatMessageDTO,
    ChatThreadDTO,
    ChatThreadNotFound,
    append_message,
    list_messages,
    rename_thread,
)
from domain.pdf_chunks import list_chunks_for_work
from features.ai_chat import AiChatError, ThreadSummary, ask, summarize_thread
from features.ai_enrichment import NO_AI_PROFILE_ERROR, default_ai_profile_id, resolve_ai_profile
from features.annotating import get_work_note, set_work_note
from features.pdf_index import find_main_pdf_for_index, index_attachment, index_is_stale
from infra.db import bind_account, bind_library

log = logging.getLogger(__name__)

#: 本进程里没有在生成它、又过了这么久还没回答，就认定中断了。
PENDING_TIMEOUT = timedelta(minutes=10)
STALE_MESSAGE = "这个问题没有等到回答（生成超时，或服务中途重启了）。请重新发一次。"
CRASH_MESSAGE = "生成回答时出错了，请重新发一次。"

#: 本进程正在后台生成的问题。带 `created_at`：SQLite 删行后会复用 id。
_running: set[tuple[int, int, datetime]] = set()
#: 让「看一眼有没有在生成 → 存问题」不被两个并发请求穿插。
_start_lock = threading.Lock()


def _key(message: ChatMessageDTO) -> tuple[int, int, datetime]:
    return message.thread_id, message.id, message.created_at


def is_generating(message: ChatMessageDTO) -> bool:
    return _key(message) in _running


def turn_state(messages: list[ChatMessageDTO]) -> str:
    """`"idle"`（可以问）｜`"pending"`（在生成）｜`"stale"`（问了但中断了，可以重问）。"""
    if not messages or messages[-1].role != "user":
        return "idle"
    last = messages[-1]
    age = datetime.now(UTC).replace(tzinfo=None) - last.created_at
    return "pending" if is_generating(last) or age < PENDING_TIMEOUT else "stale"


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


def _answer(
    session, account_id: int, work, thread: ChatThreadDTO, asked: ChatMessageDTO, *,
    store, transport, resolve,
) -> ChatMessageDTO:
    """回答一条**已经 commit 的**用户消息。配置/LLM 错误存成 `role="system"` 消息。
    返回的回答还没 commit。"""
    connection_id = default_ai_profile_id(session, account_id=account_id)
    if connection_id is None:
        return append_message(
            session, thread.id, role="system",
            content=f"没有配置 AI 连接，没法回答。{NO_AI_PROFILE_ERROR}",
        )
    provider, model, base_url, api_key = resolve_ai_profile(session, connection_id)
    has_full_text = ensure_indexed(session, work.id, store=store)
    session.commit()
    try:
        return ask(
            session, thread, asked.content, asked=asked,
            provider=provider, model=model, base_url=base_url, api_key=api_key,
            has_full_text=has_full_text, work_context=work_context(work),
            transport=transport, resolve=resolve,
        )
    except AiChatError as exc:
        return append_message(session, thread.id, role="system", content=str(exc))


def chat_turn(
    session, account_id: int, work, thread: ChatThreadDTO, question: str, *, store, transport, resolve
) -> list:
    """同步发一轮：存用户消息 → 解析默认 AI 连接 → 问答 → 存回答。返回这一轮新增的
    消息（用户那条 + 助手/系统那条）。

    **会 commit**：用户消息（连同调用方之前的改动）在调 LLM 之前就提交了。

    配置/LLM 错误**不抛**，存成一条 `role="system"` 消息（见 `routes_chat` 文件头的
    理由）——所以调用方永远能拿到「这一轮发生了什么」。`question` 空白则什么都不做、
    返回 `[]`。
    """
    question = question.strip()
    if not question:
        return []
    asked = append_message(session, thread.id, role="user", content=question)
    session.commit()
    reply = _answer(
        session, account_id, work, thread, asked, store=store, transport=transport, resolve=resolve
    )
    return [asked, reply]


def start_turn(
    session, thread: ChatThreadDTO, question: str,
    *, on_saved: Callable[[object, list[ChatMessageDTO]], None],
) -> ChatMessageDTO | None:
    """后台生成的第一步：存下问题并 commit。这个会话还有问题在生成时返回 `None`，
    什么都不写。`on_saved(session, 新消息)` 和问题同一次提交（面板用它同步到别的窗口）。"""
    session.commit()  # 拿锁之前手里不能攥着写事务
    with _start_lock:
        messages = list_messages(session, thread.id)
        state = turn_state(messages)
        if state == "pending":
            return None
        new = []
        if state == "stale":  # 上一问中断了：在历史里留一句，别让它看着像被无视
            new.append(append_message(session, thread.id, role="system", content=STALE_MESSAGE))
        asked = append_message(session, thread.id, role="user", content=question)
        on_saved(session, [*new, asked])
        session.commit()
    return asked


def generate_reply(
    open_db, account_id: int, work, thread: ChatThreadDTO, asked: ChatMessageDTO, *,
    store, transport, resolve, on_saved: Callable[[object, list[ChatMessageDTO]], None],
) -> None:
    """后台生成回答。`open_db` 是 `app.shell.deps.db` 那种生成器依赖（请求的 session
    到这时已经不能用了）。回答先 commit，再调 `on_saved`——同步失败不丢回答。
    任何异常都落成一条可读的系统消息，不往外抛。"""
    _running.add(_key(asked))
    try:
        with contextmanager(open_db)() as session:
            bind_account(session, account_id)
            bind_library(session, work.library_id)
            try:
                reply = _answer(
                    session, account_id, work, thread, asked,
                    store=store, transport=transport, resolve=resolve,
                )
                session.commit()
            except ChatThreadNotFound:
                return  # 生成期间会话被删了
            except Exception:  # noqa: BLE001 — 后台任务没有人接异常
                log.exception("后台生成聊天回答失败 thread_id=%s", thread.id)
                session.rollback()
                if all(_key(m) != _key(asked) for m in list_messages(session, thread.id)):
                    return
                reply = append_message(session, thread.id, role="system", content=CRASH_MESSAGE)
                session.commit()
            try:
                on_saved(session, [reply])
                session.commit()
            except Exception:  # noqa: BLE001
                log.exception("聊天回答同步到其他窗口失败 thread_id=%s", thread.id)
                session.rollback()
    finally:
        _running.discard(_key(asked))


def _note_marker(thread_id: int) -> str:
    return f"【AI 聊文献 · 会话 #{thread_id}】"


def end_chat(
    session, account_id: int, library_id: int, work, thread: ChatThreadDTO, *,
    provider: str, model: str, api_key: str, base_url: str | None,
    transport, resolve, write_note: bool = True,
) -> ThreadSummary:
    """聊完了：把会话总结成摘要+建议标签，给还没取过名的会话补一个标题，
    摘要追加进文献备注。幂等：同一会话重复收尾，备注里那一段（以
    `_note_marker` 开头）原地换成最新摘要，不会越追加越多。

    和 `app/api/v1/exe.py` 的 `chatend` 命令、聊天网页的「结束对话」按钮
    共用——"结束时该做什么"只有一个住处；AI 连接没配好/`AiChatError`
    两个入口各自习惯不一样（前者回 HTTP 状态码，后者存成聊天里的
    `role="system"` 消息），留给调用方处理，这里只管总结和写备注本身。
    """
    out = summarize_thread(
        session, thread, provider=provider, model=model, api_key=api_key,
        base_url=base_url, transport=transport, resolve=resolve,
    )
    if thread.title is None and out.summary and out.summary != "没有实质讨论":
        rename_thread(session, thread.id, account_id=account_id, title=out.summary[:30])
    if write_note and out.summary != "没有实质讨论":
        marker = _note_marker(thread.id)
        block = f"{marker}\n{out.summary}"
        existing = get_work_note(session, work.id)
        old = existing.content if existing and existing.content else ""
        if marker in old:
            head, _, tail = old.partition(marker)
            _, sep, rest = tail.partition("\n\n【AI 聊文献 · 会话 #")
            new = head + block + (("\n\n【AI 聊文献 · 会话 #" + rest) if sep else "")
        else:
            new = (old.rstrip() + "\n\n" if old.strip() else "") + block
        set_work_note(session, library_id=library_id, work_id=work.id, content=new)
    return out
