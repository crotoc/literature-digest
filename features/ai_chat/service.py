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
    PdfChunkDTO,
    RetrievalHit,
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

#: 一轮问答默认检索几个块喂给模型——和 `features/pdf_index` 的检索层本身
#: 没有关系，这里只是"喂多少给模型"这一个数字，开大会推高成本和跑题概率。
DEFAULT_RETRIEVAL_LIMIT = 8
#: 多轮对话给模型看的历史轮数（一轮 = 一条用户消息+一条助手消息）。只是为了
#: 不让 context 无限变长，不是预算——真要控成本得在更上层算 token。
DEFAULT_HISTORY_TURNS = 3

#: 诚实回复——AI 判断（`_route_via_outline`）既没能靠元信息/目录直接答，
#: 也选不出该看哪个章节、该搜什么关键词时用。**这不是"跳过 LLM 省成本"**：
#: 判断这件事本身已经调了一次 LLM（便宜的结构化小请求，不带正文），只是
#: 没找到能喂给"回答"这一步的材料，不该让"回答"那次更贵的调用去凭空编。
#: 只在 `has_full_text=True`（这篇确实有索引过的全文）却找不到材料时用；
#: 这篇压根没有全文索引是另一种情况，见 `NO_CONTEXT_MESSAGE`。
NO_HITS_MESSAGE = "没有在这篇文献的正文里检索到和这个问题相关的段落，换个问法再试试？"

#: 没有全文索引、连标题/摘要都没有（或调用方没传 `work_context`）时的诚实
#: 回复——同样不调 LLM。正常情况下几乎不会撞上：导入的文献几乎总有标题。
NO_CONTEXT_MESSAGE = (
    "这篇没有可用的全文索引，标题和摘要也拿不到，没法回答——"
    "先去补一下这篇的标题/摘要，或者挂一个主 PDF 附件再回来。"
)

# ── 全文状态：告诉模型「有全文」，并处理问「有没有全文」的问题 ────────────────
#
# 起因（2026-12-07 实际发生过）：第一步 `_route_via_outline` 只给章节名/元信息/
# 问题，从没说过全文已经索引好，模型被问 "Do you have fulltext?" 就直接答
# "No"；PDF 到位前那几句「没有全文」又留在历史里，带着后面的回答一起错。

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
    """拼在两次 LLM 调用的 system 提示后面。没有任何块就返回空串。"""
    chunk_count, page_count, sections = _index_status(db, work_id)
    if not chunk_count:
        return ""
    return (
        f"\n\n【全文状态】这篇文献的 PDF 全文已经索引好、可以查阅：{chunk_count} 个文本块，"
        f"覆盖 {page_count} 页；识别出的章节：{'、'.join(sections) or '（无）'}。"
        "你单次看到的只是目录或其中一部分正文，这不等于没有全文——绝对不要说"
        "「没有全文」「只能看到摘要」「正文没有索引」。对话历史里的这类说法已经过时"
        "或本来就是错的，以本状态为准。"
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
    "2）按关键词检索到的片段——材料里每段会标页码，你回答里用到某一段时也要"
    "在那句话后面标注页码，格式是「（见第N页）」。这里的关键词是另一步判断"
    "挑出来的，不是用户的原话，命中的片段可能有一部分和问题不太相关，答不出"
    "来就老实说，不要硬凑。\n"
    "3）按文献的章节结构抓取的一个或几个整节原文——同样会标页码，用法一样，"
    "但这些内容是整节给的，不是挑出来的，可能有一部分和问题不太相关。\n"
    "材料里没有写的内容一律说「提供的材料里没有找到这部分信息」，不要凭常识"
    "或训练知识编造。用中文回答，除非用户用英文提问。"
)


class _ChatAnswer(BaseModel):
    answer: str


class _OutlineReaction(BaseModel):
    """每次提问（只要这篇有索引）都会先把章节名字列表报给模型，让它自己
    判断该怎么找材料——裁判权固定交给 AI，不是让关键词检索结果的"命中数"
    替它拿主意：命中非 0 不代表命中的就是真正该用的材料。三种出路可以
    同时选，见 `_OUTLINE_PROMPT`：

    - `answer` 非空：光看目录结构（章节名字列表）和/或文献元信息（标题/
      作者/期刊/年份/摘要）就能回答，不用再去抓正文——`_route_via_outline`
      直接拿这个当最终回答，不会再发第二次请求。适用于"这篇大概分几
      部分"这类问目录结构本身的问题，也适用于"作者是谁""哪年发表的"
      这类元信息问题；模型被提示过不许在这里编元信息/目录之外的具体
      内容。
    - `need_sections` 非空：需要看这些章节的正文才能回答——可以是一个，
      也可以是好几个（比如"总结全文"这类需要纵览全篇的问题，模型可以把
      所有相关章节都列进来，不再需要我们这边另写一条"广泛问题"的正则去
      猜）。
    - `search_keywords` 非空：这是个"找具体提法/数字/术语"类的问题，整节
      内容太贵/没必要，模型自己给出它判断原文可能实际用的说法（可以是
      好几个同义词/相关术语，不是只给一个——原文措辞和用户问法不一样是
      常态，列少了容易一个都搜不到，`_keyword_fts_query` 会把这些说法各自
      当短语、`OR` 起来提高覆盖面）。这条路**不依赖章节结构**，这篇压根
      没识别出任何章节时，这是唯一还能找到材料的办法。
    - `need_sections` 和 `search_keywords` 可以同时给（比如"方法部分提到
      的那个具体数值是多少"，既要看章节也要精确定位）；三项都空，表示
      模型自己判断章节列表和关键词都帮不上忙。
    """

    answer: str | None = None
    need_sections: list[str] = []
    search_keywords: list[str] = []


#: 每次提问先问模型"该怎么找材料"用的提示词——**只问"怎么找"，不问"答案是
#: 什么"**（除了"光看目录就能答"这一种例外，那种确实不需要正文，见上）,
#: 和回答本身的 `_SYSTEM_PROMPT` 分开，省得同一次调用背两个任务、模型顾此
#: 失彼。
_OUTLINE_PROMPT = (
    "你是一个帮用户在学术文献里定位内容的助手。这篇文献的全文已经索引好，你"
    "这一步看到的只是目录和元信息，正文要靠下面的第2/3条去取——不要因为眼前"
    "没有正文就说没有全文。下面会给你这篇文献识别出来的"
    "章节名字列表（可能是空的——这篇没识别出任何章节，这种情况下只能走第3"
    "条）、可能还有文献元信息（标题/作者/期刊/年份/摘要），以及用户的问题。"
    "按下面的规则只回一个结构化结果，不要加任何多余的文字，几条规则可以"
    "同时命中，不是只能选一条：\n"
    "1）如果光看这份目录结构和/或文献元信息就能回答这个问题（比如问这篇"
    "大概分几部分、大致讨论了哪些主题、作者是谁、发表在哪个期刊、哪年"
    "发表的），把答案写进 answer。**不要在 answer 里编任何目录结构/元信息"
    "之外的具体内容**（比如编一个数据、结论、方法细节）——那种要看了正文"
    "才能答的内容，不该出现在这里。写了 answer 就不用再填下面两项。\n"
    "2）如果需要看某几个章节的正文才能回答，把需要看的章节名字列进"
    "need_sections——可以是一个，也可以是好几个，问题需要纵览全篇的话就把"
    "相关的章节都列进来；章节名字必须和列表里的完全一致，一字不差。\n"
    "3）如果这是一个「找具体提法/数字/术语」类的问题，不需要看整节、关键词"
    "检索更合适（或者这篇根本没识别出任何章节，只能走这条），把你判断原文"
    "可能实际使用的说法尽量列全，填进 search_keywords——**同义词、缩写、"
    "相关术语都算，不要只给一个词**：原文的实际用词很可能和用户的问法不"
    "一样，列少了容易一个都查不到。\n"
    "如果以上都看不出和这个问题有什么关系，三项都留空。"
)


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


#: 两个分支分别匹配"ASCII 字母数字连续串"和"非 ASCII 的单词字符连续串"——
#: 分开写是因为 Python 的 `\w` 把中文这类 Unicode 字母也算作单词字符，一个
#: 英文术语紧贴中文、中间没有空格（"baicalin的作用机制"）会被 `\w+` 当成
#: 一整个词，整句话就只有一个 token，检索基本搜不到任何东西。拆成两个分支
#: 后，ASCII 和非 ASCII 之间的边界本身也算分词点，不需要有空格。
#: 代价：连续的中文仍然整串算一个 token（不做中文分词，和 `domain/pdf_chunks`
#: 一样不在这期解决）。
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+|[^\W_a-zA-Z0-9]+", re.UNICODE)


def _keyword_fts_query(phrases: Sequence[str]) -> str | None:
    """把 AI 选出的一组关键词短语变成安全的 FTS5 MATCH 表达式。

    每个 phrase 是 AI 特意挑出来的一个术语/说法，短语内部的词序本身有
    意义——"t-test" 不该被拆成独立的 "t"/"test" 两个词分别去匹配（那样
    会把任何同时含有"t"和"test"但毫不相关的文本也算命中），所以每个
    phrase 单独按 `_TOKEN_RE` 分词后用空格拼起来、整体当一个 FTS5 短语
    （双引号包住，词序相邻才算命中）；多个 phrase 之间才用 `OR`——覆盖面
    靠 AI 多给几个同义词/说法、`OR` 铺开解决，不是靠放弱单个 phrase 内部
    的精确度。

    一个有效 token 都没有（全是空/纯标点的 phrase）返回 `None`，调用方据此
    跳过检索，不传一个空字符串给 FTS5（那本身就是语法错误）。
    """
    blocks = []
    for phrase in phrases:
        tokens = _TOKEN_RE.findall(phrase)
        if tokens:
            blocks.append('"' + " ".join(tokens) + '"')
    if not blocks:
        return None
    return " OR ".join(dict.fromkeys(blocks))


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
    limit: int,
    work_context: str | None,
    status_note: str,
    turn_note: str,
    transport,
    resolve,
) -> tuple[str | None, list[RetrievalHit], list[PdfChunkDTO]]:
    """每次提问都先跑这一步——拿这篇识别出来的章节名字列表（可能是空的）
    和文献元信息（`work_context`，标题/作者/期刊/年份/摘要，可能也是
    `None`）问模型"该怎么找材料"（`_OutlineReaction`）：裁判权固定交给
    AI，关键词检索只是 AI 可以调用的一个工具，不自己决定要不要让 AI
    介入。关键词检索和元信息这两条路都不依赖章节结构，没识别出任何章节
    的论文也能靠它们找到材料/直接回答。

    返回 `(直接答案, 关键词命中片段, 章节块列表)`，调用方按这个优先级处理：
    1. 直接答案非 `None`——模型说光看目录就能答，这就是最终回答，不用再
       调一次回答用的 LLM，后两项忽略；
    2. 关键词命中/章节块列表至少一个非空——两者可以同时有，都当材料，走
       正常的"拼 prompt 调模型"流程；
    3. 三者都空——模型判断章节列表和关键词都帮不上忙/这次请求本身失败，
       统一退回诚实兜底（`NO_HITS_MESSAGE`），**不往上抛异常**：判断这一步
       本身已经调了一次 LLM，不是"跳过调用"，只是没找到材料，不该让整轮
       问答报错。
    """
    sections = list_sections_for_work(db, work_id)
    section_note = f"章节列表：{', '.join(sections)}" if sections else "章节列表：（这篇没有识别出任何章节）"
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

    requested_sections = [s for s in dict.fromkeys(result.need_sections) if s in sections]
    section_chunks: list[PdfChunkDTO] = []
    for section in requested_sections:
        if len(section_chunks) >= limit:
            break
        section_chunks.extend(
            list_chunks_for_section(db, work_id, section, limit=limit - len(section_chunks))
        )

    keyword_hits: list[RetrievalHit] = []
    keyword_query = _keyword_fts_query(result.search_keywords)
    if keyword_query:
        keyword_hits = search(db, keyword_query, limit=limit, work_id=work_id)

    return None, keyword_hits, section_chunks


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


def ask(
    db: Session,
    thread: ChatThreadDTO,
    question: str,
    *,
    provider: str,
    model: str,
    api_key: str,
    base_url: str | None = None,
    limit: int = DEFAULT_RETRIEVAL_LIMIT,
    history_turns: int = DEFAULT_HISTORY_TURNS,
    has_full_text: bool = True,
    work_context: str | None = None,
    transport=None,
    resolve=None,
    asked: ChatMessageDTO | None = None,
) -> ChatMessageDTO:
    """问一轮，返回助手（或诚实兜底）那条消息的 DTO。

    `asked`：调用方已经存好的那条用户消息（面板后台生成走这条）；不给就由本函数
    存。两种情况下调 LLM 之前都已经 commit（见模块说明），LLM 失败时用户消息留着。

    `work_context`（文献元信息：标题/作者/期刊/年份/摘要）**不管
    `has_full_text` 是真是假都会用**——这是 `domain.works` 里已经确认过
    的结构化数据，不是从 PDF 正文猜的，比指望检索/AI 从正文里找到作者、
    期刊这类信息可靠；`has_full_text` 只决定要不要*额外*走检索/章节材料：
    - `True`（默认）：每次都先交给 AI 判断该怎么找材料（`_route_via_outline`，
      裁判权固定交给 AI，不是关键词检索的命中数；元信息和章节列表一起
      给它判断）：光看元信息和/或章节结构就能答就直接拿那个答案；需要看
      具体章节（一个或几个）就取那些章节全文；是"找个具体提法/数字/术语"
      类问题就让 AI 自己给关键词去检索（这条路不依赖章节结构，没识别出
      章节的论文也能用）；材料可以同时要。章节/关键词都选不出来、且元信息
      也没能直接回答才存一条诚实的 `role="system"` 消息（`NO_HITS_MESSAGE`）
      ——这一步已经调了一次判断用的 LLM，不是跳过调用。有材料后才调回答
      用的模型（"元信息/目录就够答"那条例外，它本身已经是最终回答），
      `citations` 存检索/章节块算出来的页码/片段，不是解析模型输出。
    - `False`（这篇没有主 PDF/没索引过）：全部依赖 `work_context` 当材料，
      **不检索、没有页码**，`citations` 恒为空列表；`work_context` 也没有
      （标题都拿不到，几乎不会发生）就存一条 `NO_CONTEXT_MESSAGE`、不调
      LLM。
    几条分支最后都走同一段"拼历史+调模型+存助手消息"，不是几套平行实现。

    例外：纯粹问「有没有全文」的短句（`_is_availability_question`）直接按索引
    状态回答，不调 LLM。有全文时两次调用都带 `_full_text_note`；历史里出现过
    「没有全文」的说法时，本轮消息前再加一句"已过时"——只改发给模型的内容，
    不改存下来的历史。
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

    status_note = _full_text_note(db, thread.work_id) if has_full_text else ""
    outdated = bool(status_note) and any(
        m["role"] == "assistant" and _NO_FULL_TEXT_CLAIM_RE.search(m["content"]) for m in history
    )
    turn_note = _OUTDATED_TURN_NOTE if outdated else ""

    if has_full_text:
        direct_answer, keyword_hits, section_chunks = _route_via_outline(
            db, thread.work_id, question, history=history,
            provider=provider, model=model, api_key=api_key, base_url=base_url,
            limit=limit, work_context=work_context, status_note=status_note, turn_note=turn_note,
            transport=transport, resolve=resolve,
        )
        if direct_answer is not None:
            answer = redact_text(direct_answer, policy=with_known_values([api_key]))
            return _reply(db, asked, role="assistant", content=answer, citations=[])
        if not keyword_hits and not section_chunks:
            return _reply(db, asked, role="system", content=NO_HITS_MESSAGE)

        parts: list[str] = []
        citations: list[dict] = []
        if work_context:
            parts.append(f"这篇文献的元信息：\n\n{work_context}")
        if keyword_hits:
            block = "\n\n".join(f"[第{h.page}页]\n{h.snippet}" for h in keyword_hits)
            parts.append(f"按 AI 选出的关键词检索到的片段：\n\n{block}")
            citations += [{"page": h.page, "snippet": h.snippet} for h in keyword_hits]
        if section_chunks:
            sections_used = list(dict.fromkeys(c.section for c in section_chunks))
            block = "\n\n".join(f"[第{c.page}页]\n{c.text}" for c in section_chunks)
            parts.append(
                f"识别出来的「{'、'.join(sections_used)}」这些章节的原文（整节原文，不是"
                f"按关键词挑出来的，可能有一部分和问题不太相关）：\n\n{block}"
            )
            citations += [{"page": c.page, "snippet": c.text[:200]} for c in section_chunks]
        user_turn = turn_note + "\n\n".join(parts) + f"\n\n问题：{question}"
    else:
        if not work_context:
            return _reply(db, asked, role="system", content=NO_CONTEXT_MESSAGE)
        user_turn = (
            f"这篇文献的元信息（没有可用的全文索引，只能依据这些回答）：\n\n"
            f"{work_context}\n\n问题：{question}"
        )
        citations = []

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
