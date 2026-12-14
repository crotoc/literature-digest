"""「标题查到好几篇、分不出是哪篇」时请 AI 裁决。

只认裸的 `provider/model/api_key`（和 `features/command_planner` 一个形状）——
「用哪个 AI 连接」是调用方（worker）的事，这里不认识连接。**AI 出错一律当作"没裁决"**
（返回 `None`），调用方退回「取最可靠的第一篇」：补摘要不该因为 AI 不在线就卡住。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from pydantic import BaseModel, Field

from adapters.llm import anthropic, openai_compat
from adapters.llm.anthropic import AnthropicError
from adapters.llm.openai_compat import OpenAiCompatError
from caps.bibformats import Record

#: `judge(这篇文献现有的信息, 候选) -> 选中第几个（从 0 数）；都不像就 None`
Judge = Callable[[Record, Sequence[Record]], int | None]

_PROVIDER_FNS = {
    "openai_compat": openai_compat.complete_structured,
    "anthropic": anthropic.complete_structured,
}
_ERRORS = (OpenAiCompatError, AnthropicError)

_SYSTEM = (
    "你在帮文献库给一条不完整的文献记录找它在 PubMed 里对应的那一篇。"
    "我会给你这条记录现有的信息，和几篇候选。只在你确信候选就是**同一篇文章**时选它"
    "（标题、作者、年份、期刊相互吻合）；预印本和正式发表版算同一篇；"
    "勘误、评论、同名但内容不同的文章不算。都不像就选 null，不要硬选。"
)


class _Pick(BaseModel):
    choice: int | None = Field(None, description="候选编号（从 0 开始）；都不是同一篇就 null")
    reason: str = Field("", description="一句话理由")


def _describe(record: Record) -> str:
    authors = ", ".join(person.family or person.literal or "" for person in record.authors[:4])
    return (
        f"标题：{record.title or '（无）'}\n作者：{authors or '（无）'}\n"
        f"年份：{record.year or '（无）'}　期刊：{record.container_title or '（无）'}\n"
        f"DOI：{record.doi or '（无）'}"
    )


def make_ai_judge(
    *, provider: str, model: str, api_key: str, base_url: str | None = None, transport=None
) -> Judge | None:
    """造一个裁决函数；provider 不认识就返回 `None`（等于没配 AI）。"""
    complete = _PROVIDER_FNS.get(provider)
    if complete is None:
        return None

    def judge(known: Record, candidates: Sequence[Record]) -> int | None:
        body = "【这条记录】\n" + _describe(known) + "\n\n" + "\n\n".join(
            f"【候选 {index}】\n{_describe(candidate)}" for index, candidate in enumerate(candidates)
        )
        kwargs: dict[str, object] = {
            "response_model": _Pick, "messages": [{"role": "user", "content": body}],
            "model": model, "api_key": api_key, "system": _SYSTEM,
        }
        if base_url:
            kwargs["base_url"] = base_url
        if transport is not None:
            kwargs["transport"] = transport
        try:
            pick = complete(**kwargs)
        except _ERRORS:
            return None
        if pick.choice is None or not 0 <= pick.choice < len(candidates):
            return None
        return pick.choice

    return judge
