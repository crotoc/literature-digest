"""features/query_planner：把一条研究意图（`intents.question_text`，一句
人话）编译成一条结构化检索式，落一条新的 `domain.intents.IntentVersion`。

`features/discovery`（E3 的另一个 feature）拿到这个版本里的 `query_json
["query"]`，原样喂给 `adapters/sources/*` 的 `search()`——本模块只管
"编译"这一步，不碰任何来源的 HTTP 请求，也不认识 `domain.works`/
`domain.jobs`。

**`query_json` 的内部结构是本模块自己的约定**（`domain/intents` 的
docstring 说得很清楚，它自己不解释这个字段）：

```
{"query": "<单条检索式字符串>", "rationale": "<编译依据，给用户看，纯展示>"}
```

只有一条 `query` 字符串，不是"每个来源各自一条"——`adapters.sources.
crossref.search`/`adapters.sources.pubmed.search` 的 `query`/`term`
参数都是自由文本关键词，没有必要为两个来源分别编译两条几乎一样的检索式；
`rationale` 只在 `source="ai"` 时存在，让用户在设置页能看懂"AI 为什么
编译出这条检索式"，不参与任何检索逻辑。

**`query_override` 的短路**：`intent.query_override` 非空时，
`compile_intent_query` 直接落一条 `source="override"` 的版本，`query_json`
里只有 `query`、没有 `rationale`，完全不调用 LLM——用户已经明确给了检索式，
没理由还让 AI 猜一遍再被覆盖掉（这也是为什么调用方不需要先检查
`query_override`再决定是否调这个函数：两条路径都走同一个入口）。

**编译失败不抛异常，落一条 `status="failed"` 的版本**：和
`features/ai_enrichment`/`features/tag_grouping` 遇到 LLM 调用失败就直接
抛 `AppError` 不一样——`domain.intents.get_latest_ready_version()` 永远
只看 `status="ready"` 的最新一条，所以"这次编译失败了"本身就该是一条可
追溯的历史记录（给设置页展示"上次编译失败，原因是…"），而不是让异常把
请求打断、什么都不落库。调用方（`app/pages/settings`）自己决定要不要把
`status == "failed"` 的返回值转成页面上的错误提示。

真正的"调用方传的 provider 不认识"（配置错误，不是"这次编译失败"）仍然
直接抛 `UnknownProvider`，不落库——和 `ai_enrichment`/`tag_grouping`
处理未知 provider 的方式一致。
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel
from sqlalchemy.orm import Session

from adapters.llm import anthropic, openai_compat
from adapters.llm.anthropic import AnthropicError
from adapters.llm.openai_compat import OpenAiCompatError
from caps.template import render_jinja
from domain.intents import IntentVersionDTO, create_intent_version, get_intent

PROVIDERS = frozenset({"openai_compat", "anthropic"})

_PROVIDER_FNS = {
    "openai_compat": openai_compat.complete_structured,
    "anthropic": anthropic.complete_structured,
}
_PROVIDER_ERRORS = (OpenAiCompatError, AnthropicError)

_SYSTEM_PROMPT = (
    "你是一个帮研究者把模糊的关注点编译成文献检索式的助手。"
    "给出的 query 要能直接喂给 Crossref/PubMed/NIH RePORTER 这类学术检索接口"
    "——优先用英文关键词（学术检索命中率更高）。"
    "**必须写成规范的布尔检索式**：同义词/近义表达放进一个用 OR 连接的括号组"
    "（多词短语加双引号），不同概念之间用 AND 连接，例如："
    '(\"Alzheimer disease\" OR \"Alzheimer\'s disease\" OR AD) AND '
    '(resilience OR \"cognitive reserve\") AND (biomarker OR imaging)。'
    "**不要只把关键词用空格并排堆在一起**——那等于要求这些词必须逐字同时出现"
    "在同一处，几乎永远查不到任何结果，是这类任务里最常见的错误输出。"
    "不要输出完整的自然语言句子，不要加任何解释性文字。"
)
_PROMPT_TEMPLATE = "研究关注点：{{ question }}"


class _QueryPlanModel(BaseModel):
    query: str
    rationale: str


class UnknownProvider(ValueError):
    """`provider` 不在 `PROVIDERS` 里。"""


def _validate_provider(provider: str) -> None:
    if provider not in PROVIDERS:
        raise UnknownProvider(f"不认识的 provider：{provider!r}（支持：{sorted(PROVIDERS)}）")


def compile_intent_query(
    db: Session,
    *,
    intent_id: int,
    provider: str,
    model: str,
    api_key: str,
    base_url: str | None = None,
    transport=None,
    resolve=None,
) -> IntentVersionDTO:
    """编译一次：读 `intent.question_text`（或短路读 `query_override`），
    落一条新的 `IntentVersion`。`provider`/`model`/`api_key`/`base_url`
    由调用方解析好再传入（和 `features/tag_grouping` 的
    `propose_ai_groups` 同一个理由：本模块不认识 `domain.connections`）。
    """
    _validate_provider(provider)
    intent = get_intent(db, intent_id)

    if intent.query_override:
        return create_intent_version(
            db,
            intent_id=intent_id,
            query_json={"query": intent.query_override},
            source="override",
        )

    prompt = render_jinja(_PROMPT_TEMPLATE, {"question": intent.question_text})
    kwargs: dict[str, object] = {
        "response_model": _QueryPlanModel,
        "messages": [{"role": "user", "content": prompt}],
        "model": model,
        "api_key": api_key,
        "system": _SYSTEM_PROMPT,
    }
    if base_url:
        kwargs["base_url"] = base_url
    if transport is not None:
        kwargs["transport"] = transport
    if resolve is not None:
        kwargs["resolve"] = resolve

    try:
        result = _PROVIDER_FNS[provider](**kwargs)
    except _PROVIDER_ERRORS as exc:
        return create_intent_version(
            db, intent_id=intent_id, query_json={}, source="ai", model=model,
            status="failed", error=str(exc),
        )

    query = result.query.strip()
    if not query:
        return create_intent_version(
            db, intent_id=intent_id, query_json={}, source="ai", model=model,
            status="failed", error="LLM 编译出的检索式是空字符串",
        )

    return create_intent_version(
        db, intent_id=intent_id, query_json={"query": query, "rationale": result.rationale},
        source="ai", model=model, status="ready",
    )


# ── 候选相关性判断（intent-pipeline-rebuild 新增）──────────────────────────
#
# `features/ai_enrichment.review_work` 是模板驱动的自由文本点评，没有结构化
# 的"该不该导入"信号——老设计里 `ReportItem.recommend` 那套结构化分数挂在
# 从没接线的 `domain/reports` 上，不能直接复用。这里单独加一次**结构化**的
# 判断，只回答"这篇候选和这条 intent 相关吗"，和 `review_work` 的点评内容
# 是两件事：候选先过这一道闸才会被导入成 work，导入之后库里展示的点评仍然
# 走 `review_work`（用户自己配的模板），不受这里影响。


class RelevanceJudgeFailed(RuntimeError):
    """判相关性这次 LLM 调用失败了（网络/额度/返回格式）。

    不像 `compile_intent_query` 把失败落成一条 `status="failed"` 的历史
    记录——相关性判断没有自己的持久化实体，调用方是 `app/worker` 里跑
    这条流水线的 job handler，捞到这个异常就该让**这一条候选**留在
    `candidates` 表里不删（下一轮/重试再判），不能当成"判定不相关"悄悄
    吞掉：那样会把一次临时的 API 故障变成一次永久丢失的候选。
    """


@dataclass(frozen=True)
class RelevanceResult:
    relevant: bool
    reason: str


class _RelevanceModel(BaseModel):
    relevant: bool
    reason: str


_RELEVANCE_SYSTEM_PROMPT = (
    "你是一个帮研究者判断一篇文献是否值得关注的助手。"
    "给定一条研究关注点和一篇候选文献的标题/摘要，判断这篇文献和这条关注点"
    "是否足够相关、值得收进文献库。只回答 relevant（true/false）和一句简短"
    "的中文理由，不要输出任何解释性文字之外的内容。摘要缺失时只凭标题判断，"
    "判断不确定时倾向 relevant=false（宁可漏掉，不要把不相关的也收进来）。"
)
_RELEVANCE_PROMPT_TEMPLATE = (
    "研究关注点：{{ question }}\n\n"
    "候选文献标题：{{ title }}\n"
    "候选文献摘要：{{ abstract }}"
)


def judge_relevance(
    db: Session,
    *,
    intent_id: int,
    candidate_title: str | None,
    candidate_abstract: str | None,
    provider: str,
    model: str,
    api_key: str,
    base_url: str | None = None,
    transport=None,
    resolve=None,
) -> RelevanceResult:
    """判一条候选和某个 intent 相不相关。`provider`/`model`/`api_key`/
    `base_url` 由调用方解析好再传入，理由同 `compile_intent_query`。

    结构化输出，不解析自由文本；LLM 调用失败直接抛 `RelevanceJudgeFailed`，
    不像 `compile_intent_query` 那样落一条"失败"记录——见该异常的 docstring。
    """
    _validate_provider(provider)
    intent = get_intent(db, intent_id)

    prompt = render_jinja(
        _RELEVANCE_PROMPT_TEMPLATE,
        {
            "question": intent.question_text,
            "title": candidate_title or "（无标题）",
            "abstract": candidate_abstract or "（无摘要）",
        },
    )
    kwargs: dict[str, object] = {
        "response_model": _RelevanceModel,
        "messages": [{"role": "user", "content": prompt}],
        "model": model,
        "api_key": api_key,
        "system": _RELEVANCE_SYSTEM_PROMPT,
    }
    if base_url:
        kwargs["base_url"] = base_url
    if transport is not None:
        kwargs["transport"] = transport
    if resolve is not None:
        kwargs["resolve"] = resolve

    try:
        result = _PROVIDER_FNS[provider](**kwargs)
    except _PROVIDER_ERRORS as exc:
        raise RelevanceJudgeFailed(str(exc)) from exc

    reason = result.reason.strip() or "（模型没给理由）"
    return RelevanceResult(relevant=result.relevant, reason=reason)
