"""features/ai_chat：对一篇已索引 PDF 的正文多轮问答——「AI 聊文献」链条
（E6 第二期）的编排层。组合 `domain/chat_threads`（存会话+消息）、
`domain/pdf_chunks`（检索，直接调，不经 `features/pdf_index`——那是跨
feature import，lint 规则 4 没有例外）、`adapters/llm`（结构化输出补全，
和 `features/ai_enrichment.review_work` 同一条调用路径）。

**本模块不认识"连接"这个概念**：`ask()` 收裸的 `provider`/`model`/
`base_url`/`api_key`，不收 `connection_id`——解析哪个 AI 连接是调用方
（`app/pages/library/routes_chat.py`）的职责，调 `features.ai_enrichment.
default_ai_profile_id`/`resolve_ai_profile`（这两个函数本来就是公开的，
`resolve_ai_profile` 的 docstring 写明是给"app 层解析完传给不认识
connections 的 feature"用的，`features/tag_grouping` 已经是这个模式）。

**"这篇有没有索引、要不要先建索引"也不是本模块的职责**：那需要
`features.pdf_index.index_attachment`，同样是跨 feature，挪到了 app 层的
路由入口（和 `app/worker/registry._run_bulk_fulltext` 同一个"app 层组合
两个 feature"理由）。本模块只管"索引已经有了（或者确实没有，搜不到就诚实
说搜不到），怎么问答"。

**事务约定（和 domain 层不同，本模块自己 commit）**：等 LLM 回答时不许攥着
SQLite 写事务——一次生成可能几分钟，期间别处的写全部 `database is locked`。
所以用户消息先 commit 再调模型，回答事后写（由调用方 commit）。调用方交进来的
session 里已有的未提交改动（比如刚建的索引、刚开的会话）会一起提交。
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from pydantic import BaseModel
from sqlalchemy.orm import Session

from adapters.llm import anthropic, openai_compat
from adapters.llm.anthropic import AnthropicError
from adapters.llm.openai_compat import OpenAiCompatError
from caps.redact import redact_text, with_known_values
from domain.chat_threads import (
    ChatMessageDTO,
    ChatThreadDTO,
    ChatThreadNotFound,
    append_message,
    list_messages,
)
from domain.pdf_chunks import (
    list_chunks_for_section,
    list_chunks_for_work,
    list_sections_for_work,
    search,
)
from infra.errors import AppError

_PROVIDER_FNS = {
    "openai_compat": openai_compat.complete_structured,
    "anthropic": anthropic.complete_structured,
}
_PROVIDER_ERRORS = (OpenAiCompatError, AnthropicError)

#: 多轮对话给模型看的历史轮数（一轮 = 一条用户消息+一条助手消息）。
DEFAULT_HISTORY_TURNS = 3

#: 没有全文索引、连标题/摘要都没有（或调用方没传 `work_context`）时的诚实
#: 回复——同样不调 LLM。正常情况下几乎不会撞上：导入的文献几乎总有标题。
NO_CONTEXT_MESSAGE = (
    "这篇没有可用的全文索引，标题和摘要也拿不到，没法回答——"
    "先去补一下这篇的标题/摘要，或者挂一个主 PDF 附件再回来。"
)

#: AI 判断「章节/关键词/全文都帮不上忙」时的诚实回复——判断这一步本身已经
#: 调了一次 LLM，不是跳过调用，只是没找到材料。
NO_HITS_MESSAGE = "没有在这篇文献的正文里检索到和这个问题相关的段落，换个问法再试试？"

# ── 全文状态：告诉模型「有全文」，并处理问「有没有全文」的问题 ────────────────

#: 整句匹配（不是 search）：只认「纯粹在问有没有全文」的短句。「全文有没有提到
#: X」「Does the full text mention X」这类是正文问题，不能被截走。认不出的问法
#: 靠 `_full_text_note` 让模型自己答对。
_ZH_PAPER = r"(?:这篇(?:文章|论文|文献)?的?)?"
_ZH_LEAD = rf"(?:请问|那么|那)?{_ZH_PAPER}(?:你)?(?:现在|目前)?(?:已经)?"
_ZH_OBJECT = rf"{_ZH_PAPER}(?:全文|pdf(?:全文)?)"
_EN_OBJECT = (
    r"(?:the |a )?(?:full[ -]?text|full (?:paper|article)|pdf)(?: access)?"
    r"(?: (?:of|for) (?:this|the) (?:paper|article|study))?"
)
_EN_TAIL = r"(?: (?:now|right now|yet|already))?"
_AVAILABILITY_PATTERNS = tuple(
    re.compile(p)
    for p in (
        rf"{_ZH_LEAD}(?:有没有|是否有|是否能看到|是否能读到|能不能看到|能不能看|能不能读到|能不能读)"
        rf"{_ZH_OBJECT}了?(?:吗|呢)?",
        rf"{_ZH_LEAD}(?:有|看到|看得到|能看到|能看|能读到|能读|读到|拿到|可以看到|可以读到)"
        rf"{_ZH_OBJECT}了?(?:吗|么|嘛|没有|没)",
        rf"(?:请问)?{_ZH_PAPER}(?:全文|pdf)(?:现在)?(?:索引(?:好|完)?|有|能用|可用|下载好)了?(?:吗|么|没有|没)",
        rf"(?:(?:so|and|ok|okay)[, ]+)?(?:do|can|could) you (?:now )?(?:have|see|read|access|get)"
        rf"(?: access to)? {_EN_OBJECT}{_EN_TAIL}",
        rf"(?:(?:so|and|ok|okay)[, ]+)?have you (?:got|read|received) {_EN_OBJECT}{_EN_TAIL}",
        rf"(?:(?:so|and|ok|okay)[, ]+)?is (?:the )?(?:full[ -]?text|pdf) "
        rf"(?:available|indexed|there|loaded|ready){_EN_TAIL}",
    )
)

#: 历史回答里「我没有全文」式的说法。只决定要不要在本轮多提醒一句，误判无害。
_NO_FULL_TEXT_CLAIM_RE = re.compile(
    r"(?:没有|无|未|缺少|拿不到|看不到)[^。！？\n]{0,12}(?:全文|正文|PDF)"
    r"|(?:全文|正文)[^。！？\n]{0,12}(?:没有|未被|未)(?:索引|提供)"
    r"|(?:根据|基于)(?:标题|元信息|摘要)"
    r"|\bno full[ -]?text"
    r"|(?:not|n't|cannot)\b[^.\n]{0,30}full[ -]?(?:text|paper)"
    r"|full[ -]?text (?:is )?(?:not|un)"
    r"|\bonly (?:have|see)\b[^.\n]{0,40}(?:metadata|abstract)",
    re.IGNORECASE,
)

_OUTDATED_TURN_NOTE = (
    "（系统注：本对话前面那些「没有全文／只能依据标题摘要」的回答已经过时，"
    "这篇的全文现在已经索引好了，不要沿用那些说法。）\n\n"
)


def _is_availability_question(question: str) -> bool:
    text = " ".join(question.lower().split()).rstrip("?？。.!！~ ")
    if re.search(r"[\u4e00-\u9fff]", text):
        text = text.replace(" ", "")
    return any(p.fullmatch(text) for p in _AVAILABILITY_PATTERNS)


def _index_status(db: Session, work_id: int) -> tuple[int, int, list[str]]:
    """（文本块数, 有文字的页数, 识别出的章节名）。"""
    chunks = list_chunks_for_work(db, work_id)
    return len(chunks), len({c.page for c in chunks}), list_sections_for_work(db, work_id)


def _full_text_note(db: Session, work_id: int) -> str:
    """拼在 system 提示后面，告诉模型全文已经在材料里了。没有任何块就返回空串。"""
    chunk_count, page_count, sections = _index_status(db, work_id)
    if not chunk_count:
        return ""
    return (
        f"\n\n【全文状态】这篇文献的全文已经发在下面的材料里：{chunk_count} 个文本块，"
        f"覆盖 {page_count} 页；识别出的章节：{'、'.join(sections) or '（无）'}。"
        "绝对不要说「没有全文」「只能看到摘要」——对话历史里的这类说法是过时的。"
    )


def _availability_answer(db: Session, work_id: int, question: str, *, has_full_text: bool) -> str:
    """「有没有全文」的确定性回答——这是系统自己知道的事实，不用问模型。"""
    english = not re.search(r"[\u4e00-\u9fff]", question)
    chunk_count, page_count, sections = _index_status(db, work_id) if has_full_text else (0, 0, [])
    if not chunk_count:
        if english:
            return (
                "No. There is no usable full-text index for this paper (no main PDF, or no text "
                "could be extracted from it), so I can only use the title/abstract metadata."
            )
        return (
            "没有。这篇目前没有可用的全文索引（没有主 PDF 附件，或这个 PDF 抽不出文字），"
            "只能依据标题/摘要等元信息回答。"
        )
    if english:
        listed = f" Sections detected: {', '.join(sections)}." if sections else ""
        return (
            f"Yes. The full-text PDF is indexed ({chunk_count} text chunks over {page_count} "
            f"page(s)).{listed} Ask me anything about the body of the paper."
        )
    listed = f"识别出的章节：{'、'.join(sections)}。" if sections else ""
    return (
        f"有。这篇的全文 PDF 已经索引好了（{chunk_count} 个文本块，覆盖 {page_count} 页）。"
        f"{listed}可以直接问正文内容。"
    )


_SYSTEM_PROMPT = (
    "你是一个帮用户理解某一篇学术文献的助手。你只能依据用户消息里提供的"
    "材料回答问题，材料有以下几种可能，区别对待：\n"
    "1）这篇文献的元信息（标题/作者/期刊/年份/摘要）——这种材料没有页码，"
    "不要编页码；如果这是你手头唯一的材料，不要暗示自己读过全文，如实用"
    "「根据标题和摘要来看……」这类措辞。\n"
    "2）这篇文献的正文——按页标注，可能是全文，也可能只是其中一部分（某几节、"
    "或按关键词挑出来的片段），回答里用到某一段时也要在那句话后面标注页码，"
    "格式是「（见第N页）」；材料明显只是部分内容时，答不出来就老实说，"
    "不要硬凑。\n"
    "材料里没有写的内容一律说「提供的材料里没有找到这部分信息」，不要凭常识"
    "或训练知识编造。用中文回答，除非用户用英文提问。"
)


class _ChatAnswer(BaseModel):
    answer: str


class _OutlineReaction(BaseModel):
    """AI 判断该怎么找材料，几条出路可以同时选，见 `_OUTLINE_PROMPT`。"""

    answer: str | None = None
    need_full_text: bool = False
    need_sections: list[str] = []
    search_keywords: list[str] = []


_OUTLINE_PROMPT = (
    "你是一个帮用户在学术文献里定位内容的助手。下面会给你这篇文献识别出来的"
    "章节名字列表（可能是空的）、可能还有文献元信息，以及用户的问题。按下面"
    "的规则只回一个结构化结果，不要加多余文字：\n"
    "1）光看目录结构/元信息就能答（问大概分几部分、作者是谁、哪年发表），"
    "写进 answer，不要编目录/元信息之外的具体内容。\n"
    "2）要纵览全篇才能答（总结全文、列出全文所有图/所有小标题、问题跨越"
    "好几个不相关的章节），need_full_text 填 true。\n"
    "3）只需要看某几个章节的正文，need_sections 填那些章节名（可以多个，"
    "必须和列表里的完全一致）。\n"
    "4）只是找个具体提法/数字/术语，search_keywords 填你判断原文可能实际"
    "使用的说法（列够几个同义词，不要只给一个——原文措辞和用户问法常不"
    "一样）。\n"
    "2/3/4 可以同时选；都看不出和问题有什么关系就全部留空。"
)


_TOKEN_RE = re.compile(r"[A-Za-z0-9]+|[^\W_a-zA-Z0-9]+", re.UNICODE)


def _keyword_fts_query(phrases: Sequence[str]) -> str | None:
    """AI 选的关键词短语变成 FTS5 MATCH 表达式：每个短语内部词序相邻匹配
    （不拆成独立 token，否则"t-test"会被拆成"t"和"test"分别匹配），多个
    短语之间用 OR——覆盖面靠多给几个短语，不是靠放弱单个短语的精确度。"""
    blocks = []
    for phrase in phrases:
        tokens = _TOKEN_RE.findall(phrase)
        if tokens:
            blocks.append('"' + " ".join(tokens) + '"')
    return " OR ".join(dict.fromkeys(blocks)) if blocks else None


#: LLM 调用失败时额外重试几次（第一次保持多轮原样，重试改用「压平历史」，见 `_complete`）。
LLM_RETRIES = 2


def _flatten_history(messages: Sequence[dict]) -> list[dict]:
    """把「历史多轮 + 最后一条用户消息」压成一条 user 消息。"""
    if len(messages) <= 1:
        return list(messages)
    *history, last = messages
    lines = [f"{'用户' if m['role'] == 'user' else '助手'}：{m['content']}" for m in history]
    return [{
        "role": "user",
        "content": "之前的对话（仅供理解上下文）：\n" + "\n".join(lines) + "\n\n---\n" + last["content"],
    }]


def _complete(provider: str, kwargs: dict):
    """调一次结构化补全，失败自动重试。

    ★ 为什么重试要**压平历史**：DeepSeek 的 JSON mode 在多轮对话（历史里有 assistant 的
    回答）时会偶发地输出一长串空白就结束，于是解析失败——真实环境里第二轮提问连续失败过。
    同一份内容压成一条 user 消息就正常。第一次仍按原样发（多数时候没问题，且保留角色结构），
    只有失败才换形状。
    """
    last: Exception | None = None
    messages = kwargs["messages"]
    for attempt in range(1 + LLM_RETRIES):
        attempt_kwargs = kwargs if attempt == 0 else {**kwargs, "messages": _flatten_history(messages)}
        try:
            return _PROVIDER_FNS[provider](**attempt_kwargs)
        except _PROVIDER_ERRORS as exc:
            last = exc
    assert last is not None
    raise last


class AiChatError(AppError):
    """调 LLM 失败，或者模型没能输出可解析的回答。"""

    status_code = 502
    code = "ai_chat_error"


def _history_for_llm(messages: Sequence[ChatMessageDTO], *, turns: int) -> list[dict]:
    """最近 `turns` 轮（一轮=一条 user+一条 assistant）喂给模型，过滤掉
    `role="system"` 的诚实兜底消息——那是说给用户看的（"没搜到相关段落"），
    不是对话的一部分，喂回模型只会让它误以为自己说过这句话。
    """
    usable = [m for m in messages if m.role in ("user", "assistant")]
    recent = usable[-(turns * 2):] if turns > 0 else []
    return [{"role": m.role, "content": m.content} for m in recent]


def _reply(
    db: Session, asked: ChatMessageDTO, *, role: str, content: str, citations: list | None = None
) -> ChatMessageDTO:
    """写回答。生成期间没有锁，会话可能已经被删掉（SQLite 还会把 id 发给新会话），
    所以先确认那条问题还在；不在就抛 `ChatThreadNotFound`，什么都不写。"""
    db.expire_all()  # 别拿本 session 缓存的旧行当「还在」
    if not any(
        m.id == asked.id and m.created_at == asked.created_at for m in list_messages(db, asked.thread_id)
    ):
        raise ChatThreadNotFound(f"会话不存在：{asked.thread_id}")
    return append_message(db, asked.thread_id, role=role, content=content, citations=citations)


def _route_via_outline(
    db: Session,
    work_id: int,
    question: str,
    *,
    history: list[dict],
    provider: str,
    model: str,
    api_key: str,
    base_url: str | None,
    work_context: str | None,
    status_note: str,
    turn_note: str,
    transport,
    resolve,
) -> tuple[str | None, list[str], list[dict]]:
    """问 AI 该怎么找材料。返回 `(直接答案, 材料块文字列表, citations)`。
    直接答案非空就是最终回答；否则材料块列表可能是 0/1/多块，拼起来当
    回答用那次调用的材料。章节/关键词都不设数量上限——"要这节"或"AI 选的
    关键词命中的"就是要全部，不是抽样，不然又会悄悄漏掉内容。"""
    sections = list_sections_for_work(db, work_id)
    section_note = f"章节列表：{', '.join(sections)}" if sections else "章节列表：（没有识别出任何章节）"
    meta_note = f"文献元信息：\n{work_context}\n\n" if work_context else ""
    outline_turn = f"{turn_note}{meta_note}{section_note}\n\n问题：{question}"
    kwargs: dict[str, object] = {
        "response_model": _OutlineReaction,
        "messages": [*history, {"role": "user", "content": outline_turn}],
        "model": model,
        "api_key": api_key,
        "system": _OUTLINE_PROMPT + status_note,
    }
    if base_url:
        kwargs["base_url"] = base_url
    if transport is not None:
        kwargs["transport"] = transport
    if resolve is not None:
        kwargs["resolve"] = resolve

    db.commit()  # 等模型期间不持有事务
    try:
        result = _complete(provider, kwargs)
    except _PROVIDER_ERRORS:
        return None, [], []

    if result.answer and result.answer.strip():
        return result.answer.strip(), [], []

    parts: list[str] = []
    citations: list[dict] = []

    if result.need_full_text:
        chunks = list_chunks_for_work(db, work_id)
        if chunks:
            block = "\n\n".join(f"[第{c.page}页]\n{c.text}" for c in chunks)
            parts.append(f"全文：\n\n{block}")
        return None, parts, citations

    for section in dict.fromkeys(result.need_sections):
        if section not in sections:
            continue
        chunks = list_chunks_for_section(db, work_id, section)
        if not chunks:
            continue
        block = "\n\n".join(f"[第{c.page}页]\n{c.text}" for c in chunks)
        parts.append(f"「{section}」这节的原文：\n\n{block}")
        citations += [{"page": c.page, "snippet": c.text[:200]} for c in chunks]

    keyword_query = _keyword_fts_query(result.search_keywords)
    if keyword_query:
        hits = search(db, keyword_query, work_id=work_id, limit=None)
        if hits:
            block = "\n\n".join(f"[第{h.page}页]\n{h.snippet}" for h in hits)
            parts.append(f"按关键词检索到的片段：\n\n{block}")
            citations += [{"page": h.page, "snippet": h.snippet} for h in hits]

    return None, parts, citations


def ask(
    db: Session,
    thread: ChatThreadDTO,
    question: str,
    *,
    provider: str,
    model: str,
    api_key: str,
    base_url: str | None = None,
    history_turns: int = DEFAULT_HISTORY_TURNS,
    has_full_text: bool = True,
    work_context: str | None = None,
    transport=None,
    resolve=None,
    asked: ChatMessageDTO | None = None,
) -> ChatMessageDTO:
    """问一轮，返回助手（或诚实兜底）那条消息的 DTO。

    有索引就先问 AI 该怎么找材料（`_route_via_outline`）：光看目录/元信息
    就能答、要看哪几节、要搜什么关键词、还是要纵览全文——章节/关键词/全文
    一旦选中就是整个给，没有数量上限（曾经悄悄截断过，别再加回来）。都
    帮不上忙才存 `NO_HITS_MESSAGE`；压根没有索引也没有元信息才存
    `NO_CONTEXT_MESSAGE`。两种情况都不调回答用的 LLM。

    `asked`：调用方已经存好的那条用户消息（面板后台生成走这条）；不给就由本函数
    存。两种情况下调 LLM 之前都已经 commit（见模块说明），LLM 失败时用户消息留着。

    例外：纯粹问「有没有全文」的短句（`_is_availability_question`）直接按索引
    状态回答，不调 LLM。
    """
    prior_messages = list_messages(db, thread.id)
    if asked is None:
        asked = append_message(db, thread.id, role="user", content=question)
    else:
        # 历史只取这个问题之前的（同一会话别的入口可能在它之后又写了东西）
        position = next((i for i, m in enumerate(prior_messages) if m.id == asked.id), None)
        prior_messages = prior_messages[:position]
    db.commit()
    history = _history_for_llm(prior_messages, turns=history_turns)

    if _is_availability_question(question):
        answer = _availability_answer(db, thread.work_id, question, has_full_text=has_full_text)
        return _reply(db, asked, role="assistant", content=answer, citations=[])

    has_index = has_full_text and bool(list_chunks_for_work(db, thread.work_id))
    if not has_index and not work_context:
        return _reply(db, asked, role="system", content=NO_CONTEXT_MESSAGE)

    status_note = _full_text_note(db, thread.work_id) if has_full_text else ""
    outdated = bool(status_note) and any(
        m["role"] == "assistant" and _NO_FULL_TEXT_CLAIM_RE.search(m["content"]) for m in history
    )
    turn_note = _OUTDATED_TURN_NOTE if outdated else ""

    if has_index:
        direct_answer, material_parts, citations = _route_via_outline(
            db, thread.work_id, question, history=history,
            provider=provider, model=model, api_key=api_key, base_url=base_url,
            work_context=work_context, status_note=status_note, turn_note=turn_note,
            transport=transport, resolve=resolve,
        )
        if direct_answer is not None:
            answer = redact_text(direct_answer, policy=with_known_values([api_key]))
            return _reply(db, asked, role="assistant", content=answer, citations=[])
        if not material_parts:
            return _reply(db, asked, role="system", content=NO_HITS_MESSAGE)
        parts = []
        if work_context:
            parts.append(f"这篇文献的元信息：\n\n{work_context}")
        parts += material_parts
    else:
        parts = [f"这篇文献的元信息（没有可用的全文索引，只能依据这些回答）：\n\n{work_context}"]
        citations = []
    user_turn = turn_note + "\n\n".join(parts) + f"\n\n问题：{question}"

    kwargs: dict[str, object] = {
        "response_model": _ChatAnswer,
        "messages": [*history, {"role": "user", "content": user_turn}],
        "model": model,
        "api_key": api_key,
        "system": _SYSTEM_PROMPT + status_note,
    }
    if base_url:
        kwargs["base_url"] = base_url
    if transport is not None:
        kwargs["transport"] = transport
    if resolve is not None:
        kwargs["resolve"] = resolve

    db.commit()  # 等模型期间不持有事务
    try:
        result = _complete(provider, kwargs)
    except _PROVIDER_ERRORS as exc:
        raise AiChatError(f"调用 LLM 失败：{exc}") from exc

    answer = redact_text(result.answer, policy=with_known_values([api_key]))
    return _reply(db, asked, role="assistant", content=answer, citations=citations)


# ── 收尾摘要（Telegram 聊天通道「聊完了」用；网页也能用）─────────────────────


class ThreadSummary(BaseModel):
    """一场聊天的收尾：写进文献备注的摘要 + AI 建议的标签。"""

    summary: str
    tags: list[str] = []


_SUMMARY_PROMPT = (
    "你在为用户整理一场关于某一篇学术文献的聊天记录。请输出：\n"
    "1）summary：用中文写一段简明摘要（不超过 300 字），只写聊天里**已经讨论出来的"
    "要点和结论**，包括用户关心的问题和得到的答案；不要补充聊天里没有的内容，"
    "聊天里没有实质内容就如实写「没有实质讨论」。\n"
    "2）tags：从聊天内容里提炼 0-5 个适合给这篇文献打的短标签（中文或英文术语均可），"
    "聊天里没有依据就给空列表，不要凭空编。"
)


def summarize_thread(
    db: Session,
    thread: ChatThreadDTO,
    *,
    provider: str,
    model: str,
    api_key: str,
    base_url: str | None = None,
    transport=None,
    resolve=None,
) -> ThreadSummary:
    """把一个会话整理成「备注摘要 + 建议标签」。没有任何 user/assistant 消息时
    **不调 LLM**，直接返回「没有实质讨论」——空会话没东西可总结。
    """
    usable = [m for m in list_messages(db, thread.id) if m.role in ("user", "assistant")]
    if not usable:
        return ThreadSummary(summary="没有实质讨论", tags=[])
    transcript = "\n\n".join(
        f"{'用户' if m.role == 'user' else '助手'}：{m.content}" for m in usable
    )
    kwargs: dict[str, object] = {
        "response_model": ThreadSummary,
        "messages": [{"role": "user", "content": transcript}],
        "model": model,
        "api_key": api_key,
        "system": _SUMMARY_PROMPT,
    }
    if base_url:
        kwargs["base_url"] = base_url
    if transport is not None:
        kwargs["transport"] = transport
    if resolve is not None:
        kwargs["resolve"] = resolve
    try:
        result = _complete(provider, kwargs)
    except _PROVIDER_ERRORS as exc:
        raise AiChatError(f"调用 LLM 失败：{exc}") from exc
    policy = with_known_values([api_key])
    return ThreadSummary(
        summary=redact_text(result.summary, policy=policy).strip(),
        tags=[t.strip() for t in result.tags if t.strip()][:5],
    )
