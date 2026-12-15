"""NIH RePORTER（`https://api.reporter.nih.gov`）的查询适配器：按关键词搜
NIH 资助的在研/已结项项目，查回标准化的 `caps.bibformats.Record`。

和 `adapters/sources/crossref.py`/`pubmed.py` 同一个形状（`search()` 返回
`list[tuple[source_id, Record]]`，`source_id` 是跨轮去重的 key；真正的
HTTP 请求走 `caps/httpfetch.fetch()`）——但这是一个**项目**，不是一篇能引用
的出版物：没有 DOI/PMID，`Record.item_type` 固定是 `"grant"`
（`caps.bibformats.ITEM_TYPES` 2026-11-29 新增的一种）。

2026-11-29 新增——V1（`literature-digest`）的 `sources/nih_reporter.py` 当年
就有这个数据源，专门挂在几个阿尔茨海默机制 topic 上（小血管病/UPR/
losartan，后来合并进了 V2 的 `neuropsychiatric_cross_disease`），用来在
论文发表之前，从"钱往哪流"这个信号更早一步看到研究方向的苗头。V2 重写
三层架构时漏掉了这个数据源，这次补上。

RePORTER 的 API **不需要** API key（公开的政府数据），没有 `adapters.sources.
crossref`/`pubmed` 那种"polite pool"/API key 配额概念，所以 `search()`/
`check()` 都不收凭据参数。
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from caps.bibformats import Person, Record
from caps.httpfetch import HttpFetchError, RateLimiter, default_resolve, fetch
from caps.probe import ProbeResult, fail, ok

API_URL = "https://api.reporter.nih.gov/v2/projects/search"

#: 探测用的关键词——选一个确定长期有大量在研项目的常见词，只验证"API 通不通"，
#: 不关心具体查到哪些项目。
_PROBE_QUERY = "cancer"


class NihReporterError(Exception):
    """RePORTER 返回了非 2xx 状态码，或者 `caps/httpfetch` 本身传输失败。"""


def _criteria(query: str, *, since: date | None) -> dict[str, Any]:
    criteria: dict[str, Any] = {
        # operator 用 "advanced" 而不是 "and"——"and" 是 RePORTER 自己的朴素分词
        # 匹配（"所有词都要出现"），根本不解析括号/AND/OR 这些布尔语法，而且
        # "and"/"or" 本身在它的停用词表里会被当词干扔掉；一条
        # `(A OR B) AND (C OR D)` 式的 query 喂给 "and" 会被打散成"A/B/C/D 都
        # 要同时出现"，OR 分组越多越难全部命中，查到 0 条。"advanced" 才是
        # RePORTER 真正支持嵌套布尔语法（括号/AND/OR/NOT/引号短语）的模式——
        # 实测同一条检索式，"and" 查到 0 条，"advanced" 查到 264 条。
        "advanced_text_search": {"operator": "advanced", "search_field": "all", "search_text": query},
        "include_active_projects": True,
    }
    if since is not None:
        # RePORTER 的 `award_notice_date` 只收 "YYYY-MM-DD"。用它做"只看最近
        # N 天批准的"——和 crossref 的 `from-pub-date` 同一个思路，但这里
        # 过滤的是"批文日期"，不是"发表日期"（项目本来就没有发表日期）。
        criteria["award_notice_date"] = {"from_date": since.strftime("%Y-%m-%d")}
    return criteria


def search(
    query: str,
    *,
    since: date | None = None,
    limit: int = 20,
    rate_limiter: RateLimiter | None = None,
    transport=None,
    resolve=default_resolve,
) -> list[tuple[str, Record]]:
    """按关键词搜一批 NIH 资助项目。返回 `(appl_id, Record)` 的列表，
    `appl_id` 是这条结果的 source_id。

    `query` 直接当 RePORTER 的 `advanced_text_search.search_text`——和
    `features/query_planner` 编译给 crossref/pubmed 的是**同一条**布尔检索式
    （`'Alzheimer AND ("small vessel disease" OR cerebrovascular OR ...)'`
    这种写法两边都认），不单独编译一条"RePORTER 专用"检索式，省一次 LLM
    调用。

    固定按 `award_notice_date` 降序取第一页最多 `limit` 条，不翻页——理由
    和 `adapters.sources.crossref.search` 一致：`features/discovery` 的
    `candidate_limit` 本身不大，一页够用。
    """
    payload = json.dumps({
        "criteria": _criteria(query, since=since),
        "limit": limit,
        "offset": 0,
        "sort_field": "award_notice_date",
        "sort_order": "desc",
    }).encode()
    try:
        result = fetch(
            API_URL, method="POST", headers={"Content-Type": "application/json"}, body=payload,
            rate_limiter=rate_limiter, transport=transport, resolve=resolve,
        )
    except HttpFetchError as exc:
        raise NihReporterError(f"搜索 NIH RePORTER 失败：{query}") from exc

    if result.status_code >= 400:
        raise NihReporterError(f"NIH RePORTER 返回 {result.status_code}：{query}")

    document = json.loads(result.content)
    results = []
    for record in document.get("results") or []:
        appl_id = record.get("appl_id") or record.get("core_project_num")
        if not appl_id:
            continue
        results.append((str(appl_id), _record_from_project(record)))
    return results


def _record_from_project(project: dict) -> Record:
    pis = tuple(
        Person(literal=p.get("full_name", ""))
        for p in project.get("principal_investigators") or []
        if p.get("full_name")
    )
    fiscal_year = project.get("fiscal_year")
    organization = (project.get("organization") or {}).get("org_name")
    return Record(
        item_type="grant",
        title=project.get("project_title") or str(project.get("appl_id") or ""),
        authors=pis,
        year=int(fiscal_year) if fiscal_year else None,
        #: 没有期刊/出版方概念——借 `publisher` 放资助机构/承接机构名，
        #: 卡片上好歹有个地方能看出"这是谁的项目"。
        publisher=organization,
        url=project.get("project_detail_url"),
        abstract=project.get("abstract_text") or project.get("phr_text"),
        note=f"activity_code={project.get('activity_code')}" if project.get("activity_code") else None,
    )


def check(
    config: Any = None,
    *,
    transport=None,
    resolve=default_resolve,
) -> ProbeResult:
    """满足 `caps.probe.CheckFn` 协议：测一次到 RePORTER 的真实连通性。

    `config` 这个位置参数纯粹是为了和 `crossref.check`/`pubmed` 的 probe
    函数同一个调用约定——RePORTER 不需要任何凭据，这里不读它的任何字段。
    """
    try:
        results = search(_PROBE_QUERY, limit=1, transport=transport, resolve=resolve)
    except NihReporterError as exc:
        return fail(f"查询 NIH RePORTER 失败：{exc}")
    if not results:
        return fail(f"测试关键词查无结果：{_PROBE_QUERY!r}（这不代表 API 本身有问题）")
    return ok("NIH RePORTER 连接正常", probe_query=_PROBE_QUERY)


__all__ = ["API_URL", "NihReporterError", "check", "search"]
