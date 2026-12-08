"""features/discovery：按 `features/query_planner` 编译好的检索式，去
这个意图挂的每种"搜索类型"（`domain.intents.SEARCH_KINDS`：`literature`
→ Crossref+PubMed，`grant` → NIH RePORTER）各跑一轮搜索，把"没见过的"
结果落成 `domain.intents.Candidate`，供设置页展示、或交给
`app/worker/intent_pipeline` 接着判相关性/入库/推送。

组合 `adapters/sources/{crossref,pubmed,nih_reporter}` + `domain/{intents,
works,libraries,connections,jobs}`。本模块不开表。

★ **不再认识 `domain.schedules`**：定时触发"跑哪些到期的 intent"这件事
2026-11-27 搬到了 `app/worker/intent_pipeline.enqueue_due_intents`——原因
是它现在要排队而不是同步跑完（排队要调 `app/` 层的 `enqueue_run_intent`，
而 `features/discovery` 不能 import `app/`，依赖方向反了）。本模块只管
"跑一次发现"这一件事，"谁来定期调它"不再是这里的知识。

**两层去重**，缺一不可：

1. `domain.intents.is_seen()`——"这个 intent 这一轮之前见过这条
   `(source, source_id)` 吗"，跨轮增量的核心机制，防止同一个检索式一直
   命中同一批旧文献就一直重复入候选。
2. 本模块自己加的"已经在库里了吗"——用 `domain.works.find_by_identifier`
   按 DOI/PMID 查这个账号能看到的**所有**库（`domain.libraries.
   list_libraries_for_account`），命中就直接 `mark_seen` 跳过、不建候选。
   这一层是`domain/intents`自己不会做的（它不认识 `domain.works`），
   道理很直接：用户已经手动收进库里的文献，不该被研究雷达当"新发现"
   再播报一遍。两层共用同一张 `intent_seen` 标记表，命中任一层都会写
   标记，这样下一轮两层都不用再查一次。**没有 doi/pmid 概念的来源**
   （目前只有 `nih_reporter`，项目不是出版物）不参与这一层，这类候选
   只靠第一层跨轮去重。

**`run_discovery` 失败不抛异常，落一条 `status="failed"`（或"部分类型
失败但整体 succeeded"）的 `DiscoveryRun`**——和
`features/query_planner.compile_intent_query` 同一个理由：这是一次可能
被 cron 触发的后台动作，失败本身是需要留痕展示给用户看的正常结果，不该
让异常把调用方打断。

**按搜索类型独立成败**（2026-11-29 起，取代了"任一来源报错就整次运行
失败"那条旧纪律）：`literature`/`grant` 各自的检索请求分开
try/except，互不拖累——只有这个意图挂的**全部**类型都报错才判整次运行
`status="failed"`；有任意一种成功就是 `"succeeded"`，失败的那种留一条
`error` 备注，不会因为整体状态是"成功"就把它悄悄吞掉。`discovery_runs`
的 `status` 仍然只有粗粒度的 `running`/`succeeded`/`failed`（没有新增
"部分成功"这个状态值）——"是不是所有类型都成功"这件事体现在 `error`
字段有没有内容，不是靠多一个状态值表达。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from adapters.sources.crossref import CrossrefError
from adapters.sources.crossref import search as _crossref_search
from adapters.sources.nih_reporter import NihReporterError
from adapters.sources.nih_reporter import search as _nih_reporter_search
from adapters.sources.pubmed import PubMedError
from adapters.sources.pubmed import search as _pubmed_search
from caps.bibformats import Record
from caps.httpfetch import RateLimiter, default_resolve
from caps.secrets import derive_key
from domain.connections import get_decrypted_secret, list_connections
from domain.intents import (
    DiscoveryRunDTO,
    create_candidate,
    create_discovery_run,
    finish_discovery_run,
    get_intent,
    get_latest_ready_version,
    is_seen,
    mark_seen,
)
from domain.jobs import create_job, transition
from domain.libraries import list_libraries_for_account
from domain.works import find_by_identifier
from infra.config import settings

SOURCES = ("crossref", "pubmed", "nih_reporter")
#: 一种"搜索类型"（`domain.intents.SEARCH_KINDS`）展开成具体跑哪几个数据源
#: 适配器——`domain/intents` 自己不知道这个映射（刻意无知，见该模块
#: docstring），这张表才是"literature 具体是哪几个来源"这件事唯一的住处。
_SEARCH_KIND_SOURCES = {
    "literature": ("crossref", "pubmed"),
    "grant": ("nih_reporter",),
}
#: 没有 doi/pmid 概念的来源（目前只有 nih_reporter）不参与"已经在库里了吗"
#: 这层去重——那层去重问的是"用户是不是已经手动按 DOI/PMID 导入过这篇
#: 文献"，对一个没有 DOI/PMID 的资助项目这个问题没有意义。
_SOURCE_IDENTIFIER_SCHEME = {"crossref": "doi", "pubmed": "pmid"}
_SOURCE_CONFIG_KEY = "source"
_CONNECTIONS_SECRET_PURPOSE = "connections"

JOB_KIND = "discovery_run"
_JOB_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}

# 三个数据源各自的请求限速，数值和 `features/metadata_lookup` 一致（前两个）
# ——两个 feature 之间禁止互相 import（规则 4），这组常量只能各留一份。
# NIH RePORTER 没有公开的限速文档，借用和 crossref 同一档（1 次/秒）保守起步。
_CROSSREF_RATE_LIMITER = RateLimiter(min_interval_seconds=1.0)
_PUBMED_RATE_LIMITER = RateLimiter(min_interval_seconds=0.34)
_NIH_REPORTER_RATE_LIMITER = RateLimiter(min_interval_seconds=1.0)




class IntentDisabled(ValueError):
    """意图已停用，不能跑发现。"""


class NoReadyQuery(ValueError):
    """这个意图还没有一条 `status == "ready"` 的检索式版本。"""


def _connections_secret_key() -> str:
    cfg = settings()
    return derive_key(cfg.app_secret_key, salt=cfg.app_secret_salt, purpose=_CONNECTIONS_SECRET_PURPOSE)


def _find_source_connection(db, *, account_id: int, source: str):
    connections = list_connections(db, account_id=account_id, kind="source_credential", enabled_only=True)
    candidates = [c for c in connections if c.config.get(_SOURCE_CONFIG_KEY) == source]
    if not candidates:
        return None
    defaults = [c for c in candidates if c.is_default]
    return (defaults or candidates)[0]


def _record_to_payload(record: Record) -> dict:
    return {
        "item_type": record.item_type,
        "title": record.title,
        "authors": [
            {"family": p.family, "given": p.given, "literal": p.literal} for p in record.authors
        ],
        "year": record.year,
        "month": record.month,
        "day": record.day,
        "container_title": record.container_title,
        "volume": record.volume,
        "issue": record.issue,
        "pages": record.pages,
        "publisher": record.publisher,
        "doi": record.doi,
        "pmid": record.pmid,
        "isbn": record.isbn,
        "issn": record.issn,
        "url": record.url,
        "abstract": record.abstract,
        "language": record.language,
        "note": record.note,
    }


def _date_window(lookback_days: int, *, today: date) -> tuple[str, str, str]:
    """返回 `(crossref_from_pub_date, pubmed_mindate, pubmed_maxdate)`。两个
    来源的日期格式不一样（`"YYYY-MM-DD"` vs `"YYYY/MM/DD"`），换算是本模块
    的职责，两个 `adapters.sources.*.search()` 只管原样拼进请求参数。"""
    since = today - timedelta(days=lookback_days)
    return (
        since.strftime("%Y-%m-%d"),
        since.strftime("%Y/%m/%d"),
        today.strftime("%Y/%m/%d"),
    )


def _already_in_library(db, *, account_id: int, source: str, source_id: str) -> bool:
    scheme = _SOURCE_IDENTIFIER_SCHEME.get(source)
    if scheme is None:
        return False
    libraries = list_libraries_for_account(db, account_id)
    return any(
        find_by_identifier(db, library_id=library.id, scheme=scheme, value=source_id) is not None
        for library in libraries
    )


def _search_source(
    db, *, account_id: int, source: str, query: str, lookback_days: int, limit: int, today: date,
    transport, resolve,
) -> list[tuple[str, Record]]:
    from_pub_date, mindate, maxdate = _date_window(lookback_days, today=today)
    connection = _find_source_connection(db, account_id=account_id, source=source)

    if source == "crossref":
        mailto = connection.config.get("mailto") if connection else None
        return _crossref_search(
            query, mailto=mailto, from_pub_date=from_pub_date, rows=limit,
            rate_limiter=_CROSSREF_RATE_LIMITER, transport=transport, resolve=resolve,
        )

    if source == "nih_reporter":
        # RePORTER 不需要凭据（公开政府数据），`connection`/`_connections_
        # secret_key` 这套身份信息完全不适用，直接传 `since`（`_date_window`
        # 算出来的 crossref 格式 "YYYY-MM-DD" 恰好和 RePORTER 要的一样）。
        since = date.fromisoformat(from_pub_date)
        return _nih_reporter_search(
            query, since=since, limit=limit,
            rate_limiter=_NIH_REPORTER_RATE_LIMITER, transport=transport, resolve=resolve,
        )

    api_key = (
        get_decrypted_secret(db, connection.id, secret_key=_connections_secret_key())
        if connection is not None
        else None
    )
    return _pubmed_search(
        query, api_key=api_key, mindate=mindate, maxdate=maxdate, retmax=limit,
        rate_limiter=_PUBMED_RATE_LIMITER, transport=transport, resolve=resolve,
    )


def run_discovery(
    db,
    *,
    account_id: int,
    intent_id: int,
    today: date | None = None,
    transport=None,
    resolve=default_resolve,
) -> DiscoveryRunDTO:
    """跑一轮发现：编译好的检索式分别喂给这个意图挂的每种搜索类型
    （`intent.search_kinds`，比如 `literature` 展开成 crossref+pubmed，
    `grant` 展开成 nih_reporter），按两层去重落新候选。

    **按搜索类型独立成败**（2026-11-29 用户决定，取代了"任一来源报错就
    整次运行失败"那条旧纪律）：`literature` 和 `grant` 各自的检索请求
    分开 try/except，一种类型报错不影响另一种类型照常产出候选——两者是
    概念上不同的事（发现新论文 / 发现新资助项目），没理由互相拖累。只有
    **挂的全部类型都报错**才判这次运行整体失败；只要有一种成功，
    `status` 就是 `"succeeded"`，失败的那一种留一条 `error` 备注（设置页
    即使在成功的结果里也会把它显示出来，不会因为状态是"成功"就悄悄吞掉
    一种类型报错这件事）。

    `intent.candidate_limit` 是这一轮最多新建多少条候选——按"类型→来源"
    展开后的顺序遍历结果，一旦新候选数够了就不再看剩下的结果（不会"看了
    但因为去重跳过"的也继续数到总数里，省下来的 HTTP 调用没有意义，但
    已经发出去的 `search()` 调用本身不按候选数提前截断——那是
    `rows`/`retmax`/`limit` 参数的事，不是这里的事）。

    `IntentDisabled`/`NoReadyQuery` 是前置校验，直接抛，不建 job/run——
    还没发生任何检索动作，不是"这次运行失败了"，是"根本没法开始这次运行"，
    不值得留一条 `DiscoveryRun` 记录。真正发出检索请求之后的失败才会落一条
    `DiscoveryRun`（`status` 看上面"按搜索类型独立成败"）。
    """
    intent = get_intent(db, intent_id)
    if not intent.enabled:
        raise IntentDisabled(f"研究意图 #{intent_id} 已停用，不能跑发现")

    version = get_latest_ready_version(db, intent_id)
    if version is None:
        raise NoReadyQuery(f"研究意图 #{intent_id} 还没有可用的检索式，请先编译一次查询")

    query = version.query_json.get("query")
    if not query:
        raise NoReadyQuery(f"研究意图 #{intent_id} 最新版本的检索式是空的")

    # §12.2：检索全部打完才开始写库。job/run 行要是建在前面，它们的写事务会一路
    # 攥过几次 HTTP 请求。
    db.commit()
    today = today or datetime.now(UTC).date()
    results: list[tuple[str, str, Record]] = []
    kind_errors: dict[str, str] = {}
    for kind in intent.search_kinds:
        try:
            for source in _SEARCH_KIND_SOURCES[kind]:
                hits = _search_source(
                    db, account_id=account_id, source=source, query=query,
                    lookback_days=intent.lookback_days, limit=intent.candidate_limit, today=today,
                    transport=transport, resolve=resolve,
                )
                results.extend((source, source_id, record) for source_id, record in hits)
        except (CrossrefError, PubMedError, NihReporterError) as exc:
            kind_errors[kind] = str(exc)

    job = create_job(db, account_id=account_id, kind=JOB_KIND)
    job = transition(db, job.id, "running", allowed=_JOB_TRANSITIONS)
    run = create_discovery_run(db, intent_id=intent_id, intent_version_id=version.id, job_id=job.id)

    if len(kind_errors) == len(intent.search_kinds):
        error = "；".join(f"{kind}：{msg}" for kind, msg in kind_errors.items())
        transition(db, job.id, "failed", reason=error, allowed=_JOB_TRANSITIONS)
        return finish_discovery_run(
            db, run.id, status="failed", candidate_count=0, new_candidate_count=0, error=error
        )

    candidate_count = 0
    new_candidate_count = 0
    for source, source_id, record in results:
        candidate_count += 1
        if new_candidate_count >= intent.candidate_limit:
            break
        if is_seen(db, intent_id=intent_id, source=source, source_id=source_id):
            continue
        if _already_in_library(db, account_id=account_id, source=source, source_id=source_id):
            mark_seen(db, intent_id=intent_id, source=source, source_id=source_id)
            continue
        mark_seen(db, intent_id=intent_id, source=source, source_id=source_id)
        create_candidate(
            db, discovery_run_id=run.id, intent_id=intent_id, source=source, source_id=source_id,
            title=record.title, url=record.url, payload=_record_to_payload(record),
        )
        new_candidate_count += 1

    transition(db, job.id, "succeeded", allowed=_JOB_TRANSITIONS)
    error = "；".join(f"{kind}：{msg}" for kind, msg in kind_errors.items()) if kind_errors else None
    return finish_discovery_run(
        db, run.id, status="succeeded", candidate_count=candidate_count,
        new_candidate_count=new_candidate_count, error=error,
    )


