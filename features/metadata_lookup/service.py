"""features/metadata_lookup 的业务逻辑：从外部数据源（Crossref/PubMed）按
DOI/PMID 查回标准化元数据，并把查到的字段填进文库里一条已有的 work（只填
空字段，不覆盖——和 `features/importing` 的合并策略一致）。

组合 `adapters/sources/{crossref,pubmed}` + `caps/httpfetch` +
`domain/{works,connections}`。本模块不开表。

**没有依赖 `domain/libraries`**：和 `features/exporting` 同一个理由——
`refresh_work_metadata` 只做"这个 work_id 是不是真的属于这个 library_id"
的边界校验（防御性的，不是访问控制），访问控制交给调用方（`app/pages`）
在路由层已经做过的 `resolve_scope`。
"""

from __future__ import annotations

import difflib
from collections.abc import Sequence
from dataclasses import dataclass

from adapters.sources.crossref import CrossrefError
from adapters.sources.crossref import lookup_by_doi as _crossref_lookup_by_doi
from adapters.sources.pubmed import PubMedError
from adapters.sources.pubmed import lookup_by_pmids as _pubmed_lookup_by_pmids
from adapters.sources.pubmed import search_ids as _pubmed_search_ids
from adapters.sources.pubmed import title_term as _pubmed_title_term
from caps.bibformats import Record
from caps.httpfetch import RateLimiter, default_resolve
from caps.secrets import derive_key
from caps.slug import slugify
from domain.connections import get_decrypted_secret, list_connections
from domain.jobs import JobDTO, create_job, transition, update_counts
from domain.works import (
    WorkDTO,
    add_identifier,
    get_work,
    list_identifiers,
    record_provenance,
    update_work,
)
from features.metadata_lookup.judge import Judge
from infra.config import settings
from infra.errors import AppError
from infra.worker_wake import wake_worker

SOURCES = frozenset({"crossref", "pubmed"})
#: 「自动」：不指定来源，按固定顺序试（见 `_refresh_auto`）。**不属于 `SOURCES`**——
#: `SOURCES` 同时是「能配凭据的外部数据源」，自动不是一个数据源。
AUTO = "auto"
REFRESH_SOURCES = SOURCES | {AUTO}
_SOURCE_IDENTIFIER_SCHEME = {"crossref": "doi", "pubmed": "pmid"}

# `source_credential` 连接本身不区分"这是给哪个外部数据源用的"——那是
# domain/connections 故意不知道的业务知识（它只认 kind 这一层）。本模块
# 自己约定：用 `config["source"]` 当判别字段，`config = {"source": "crossref",
# "mailto": "..."}` 或 `config = {"source": "pubmed"}`（PubMed 的 api_key
# 是凭据，走 secret_plain/get_decrypted_secret，不放明文 config 里）。
_SOURCE_CONFIG_KEY = "source"

# `domain.connections.get_decrypted_secret` 的 `secret_key` 是真正的 Fernet
# 密钥，不是 `infra.config.settings().app_secret_key` 本身——后者只是人能
# 管理的口令，不保证是合法的 44 字符 base64 密钥。本模块是第一个要解密
# connections 凭据的 feature，所以在这里把"用 app_secret_key + app_secret_salt
# 派生出 connections 用途的密钥"钉成约定（`caps.secrets.derive_key` 的
# `purpose` 就是为此设计的：同一个口令给不同用途派生出互不相通的密钥）。
# 之后别的 feature（如 E2 的 ai_enrichment、E5 的 fulltext）要解密别的
# connections kind，应该复用同一个 purpose="connections"——它们解密的仍是
# 同一张 `connections` 表，purpose 分的是"子系统"而不是"connection kind"。
_CONNECTIONS_SECRET_PURPOSE = "connections"


def _connections_secret_key() -> str:
    cfg = settings()
    return derive_key(cfg.app_secret_key, salt=cfg.app_secret_salt, purpose=_CONNECTIONS_SECRET_PURPOSE)


# 两个数据源各自的发布限速：Crossref 建议 polite pool 下不超过 ~1 req/s；
# PubMed 没有 API key 时是 3 req/s（間隔 ~0.34s）。按 `caps/httpfetch` 的
# README 约定，限速器是"每个数据源一个模块级单例，在多次调用之间复用"，
# 不是每次查询各建一个——否则限速完全不起作用。
_CROSSREF_RATE_LIMITER = RateLimiter(min_interval_seconds=1.0)
_PUBMED_RATE_LIMITER = RateLimiter(min_interval_seconds=0.34)

_MERGE_FIELDS = (
    "title",
    "authors",
    "year",
    "month",
    "day",
    "container_title",
    "volume",
    "issue",
    "pages",
    "publisher",
    "abstract",
    "language",
    "note",
)


class MetadataLookupFailed(AppError):
    """`adapters/sources/*` 报告查询本身失败（非 404/查无此条目）时，统一
    包成这一个异常——调用方不需要分别认识 `CrossrefError`/`PubMedError`
    两种数据源各自的异常类型。"""

    status_code = 502
    code = "metadata_lookup_failed"


@dataclass(frozen=True)
class LookupOutcome:
    record: Record | None = None
    error: str | None = None


def _validate_source(source: str) -> None:
    if source not in SOURCES:
        raise ValueError(f"不认识的来源：{source!r}（支持：{sorted(SOURCES)}）")


def _find_source_connection(db, *, account_id: int, source: str):
    connections = list_connections(db, account_id=account_id, kind="source_credential", enabled_only=True)
    candidates = [c for c in connections if c.config.get(_SOURCE_CONFIG_KEY) == source]
    if not candidates:
        return None
    defaults = [c for c in candidates if c.is_default]
    return (defaults or candidates)[0]


def _is_empty(value) -> bool:
    return value is None or value == ()


def _fill_missing_fields(db, *, existing: WorkDTO, record: Record) -> WorkDTO:
    """和 `features/importing` 里同名逻辑一字不差——两个 feature 之间禁止
    互相 import（规则 4），这段不到 15 行的策略性代码值得各自留一份，不值得
    为它单独开一个 domain/caps 模块：`domain.works.update_work` 本身刻意
    保持"覆盖式更新"的策略无关性（见该模块 README），"只填空字段"是调用方
    （feature 层）的决定，不是 domain 的不变量。"""
    updates = {}
    for name in _MERGE_FIELDS:
        current = getattr(existing, name)
        incoming = getattr(record, name)
        if _is_empty(current) and not _is_empty(incoming):
            updates[name] = incoming
    if not updates:
        return existing
    return update_work(db, existing.id, **updates)


def _record_to_payload(record: Record) -> dict:
    """落进 `work_provenance.payload_json` 的"这次查到了什么"快照——不是
    `Record` 本身（它带 `Person` 这种非 JSON 原生类型），手动摊平成普通
    dict。"""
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


def lookup_record(
    db, *, account_id: int, source: str, identifier: str, transport=None, resolve=default_resolve
) -> Record | None:
    """查一次。查无此条目返回 `None`（和两个 adapter 的约定一致，是正常
    分支）；查询本身失败（网络/5xx/响应体不符预期）抛 `MetadataLookupFailed`。

    `transport`/`resolve` 原样转发给对应的 `adapters/sources/*.lookup_by_*`
    ——和那两个 adapter 一样，是测试钩子，生产代码不传。
    """
    _validate_source(source)
    connection = _find_source_connection(db, account_id=account_id, source=source)
    try:
        if source == "crossref":
            mailto = connection.config.get("mailto") if connection else None
            return _crossref_lookup_by_doi(
                identifier,
                mailto=mailto,
                rate_limiter=_CROSSREF_RATE_LIMITER,
                transport=transport,
                resolve=resolve,
            )
        api_key = (
            get_decrypted_secret(db, connection.id, secret_key=_connections_secret_key())
            if connection is not None
            else None
        )
        # 单条也走 efetch：esummary 不给摘要，「回补元数据」补了个寂寞
        return _pubmed_lookup_by_pmids(
            [identifier],
            api_key=api_key,
            rate_limiter=_PUBMED_RATE_LIMITER,
            transport=transport,
            resolve=resolve,
        ).get(identifier)
    except (CrossrefError, PubMedError) as exc:
        raise MetadataLookupFailed(f"查询 {source} 失败：{identifier}") from exc


def fetch_records_by_pmids(
    db, *, account_id: int, pmids: Sequence[str], transport=None, resolve=default_resolve
) -> dict[str, Record]:
    """一批 PMID 一次取回元数据，`{pmid: Record}`，查不到的键不存在。

    和 `lookup_records` 的区别是**请求数**：后者逐个调 `lookup_record`
    （849 条 × 0.34s 限流 ≈ 5 分钟），这里走 efetch 的批量口（一批 200，
    849 条 = 5 次请求），而且**带摘要**（esummary 不返回摘要）。

    PubMed 专有：crossref 没有等价的批量端点，硬凑一个会让"这个源怎么查"
    长出第二套判断。
    """
    connection = _find_source_connection(db, account_id=account_id, source="pubmed")
    api_key = (
        get_decrypted_secret(db, connection.id, secret_key=_connections_secret_key())
        if connection is not None
        else None
    )
    try:
        return _pubmed_lookup_by_pmids(
            pmids,
            api_key=api_key,
            rate_limiter=_PUBMED_RATE_LIMITER,
            transport=transport,
            resolve=resolve,
        )
    except PubMedError as exc:
        raise MetadataLookupFailed(f"批量查询 pubmed 失败：{len(list(pmids))} 个 PMID") from exc


@dataclass(frozen=True)
class TitleMatch:
    """"按标题找回那一篇"的结果。

    `hit_count` 是 PubMed 报的**命中总数**，不是我们取回来的条数——第一条是从
    几条里挑出来的，决定了这个结果有多可信。命中 1 条和命中两万条都能产出一个
    `record`，但前者是查找、后者是猜，调用方必须能分辨。
    """

    record: Record | None = None
    identifier: str | None = None
    hit_count: int = 0
    error: str | None = None


def find_record_by_title(
    db, *, account_id: int, title: str, transport=None, resolve=default_resolve
) -> TitleMatch:
    """只给一条标题，把那一篇的完整元数据找回来。**PubMed 专有。**

    两步：`esearch` 用 `<标题>[Title]` 定位 PMID，再走和"有 PMID"**完全同一条**
    的 `lookup_record` 取元数据——所以"一条 PubMed 记录怎么变成 Record"没有
    第二个住处。

    三种结局都有意义，调用方自己决定怎么对待：
    - `hit_count == 1`：唯一命中，这是查找。
    - `hit_count == 0`：找不到。标题有错字、被截断、或者不是英文时就是这一档。
      **不退回自由词搜索**——那会把"找不到"变成"给你一篇别的"，而后者是静悄悄
      写错数据，比找不到糟得多。
    - `hit_count > 1`：按相关度取第一条（`sort="relevance"`，E-utilities 不传时
      是按最新排，不是相关度），`hit_count` 一并返回让调用方看得见。

    `crossref` 不走这里：它的 `search` 是另一套相关度语义，而这条路的全部价值
    在于 `[Title]` 那个"错了就是空"的性质，换个数据源得重新验一遍。
    """
    if not title.strip():
        return TitleMatch(error="标题是空的")
    connection = _find_source_connection(db, account_id=account_id, source="pubmed")
    api_key = (
        get_decrypted_secret(db, connection.id, secret_key=_connections_secret_key())
        if connection is not None
        else None
    )
    try:
        term = _pubmed_title_term(title)
        hit_count, pmids = _pubmed_search_ids(
            term,
            api_key=api_key,
            retmax=1,
            sort="relevance",
            rate_limiter=_PUBMED_RATE_LIMITER,
            transport=transport,
            resolve=resolve,
        )
    except PubMedError as exc:
        return TitleMatch(error=str(exc))

    if not pmids:
        return TitleMatch(hit_count=hit_count)

    pmid = pmids[0]
    try:
        record = lookup_record(
            db,
            account_id=account_id,
            source="pubmed",
            identifier=pmid,
            transport=transport,
            resolve=resolve,
        )
    except MetadataLookupFailed as exc:
        return TitleMatch(identifier=pmid, hit_count=hit_count, error=str(exc))
    return TitleMatch(record=record, identifier=pmid, hit_count=hit_count)


def lookup_records(
    db, *, account_id: int, source: str, identifiers, transport=None, resolve=default_resolve
) -> dict[str, LookupOutcome]:
    """批量查询，单个失败隔离——不影响其它 identifier 的结果。本模块不内置
    任何批量进度编排（没有依赖 `domain.jobs`）：调用方（比如未来回抓一批
    文献元数据的报告分析流程）自己决定要不要把每一项包成一个子 job。"""
    outcomes: dict[str, LookupOutcome] = {}
    for identifier in identifiers:
        try:
            record = lookup_record(
                db,
                account_id=account_id,
                source=source,
                identifier=identifier,
                transport=transport,
                resolve=resolve,
            )
        except MetadataLookupFailed as exc:
            outcomes[identifier] = LookupOutcome(error=str(exc))
        else:
            outcomes[identifier] = LookupOutcome(record=record)
    return outcomes


def refresh_work_metadata(
    db,
    *,
    account_id: int,
    library_id: int,
    work_id: int,
    source: str,
    identifier: str | None = None,
    judge: Judge | None = None,
    transport=None,
    resolve=default_resolve,
) -> WorkDTO:
    """用 `source` 查一次元数据，把查到的字段只填进当前为空的部分（不覆盖
    已有字段），并记一条 `work_provenance`。

    `identifier` 不给时，从这条 work 已有的标识符里按 `source` 对应的
    scheme（doi/pmid）取——这是最常见的用法："这条文献已经有 DOI 了，去
    Crossref 查一下完整元数据补上"。显式传 `identifier` 是给"这条文献还
    没有标识符，但我知道它的 DOI/PMID 是什么"这种场景用的。
    """
    if source == AUTO:
        return _refresh_auto(
            db, account_id=account_id, library_id=library_id, work_id=work_id,
            judge=judge, transport=transport, resolve=resolve,
        )
    _validate_source(source)
    work = get_work(db, work_id)
    if work.library_id != library_id:
        raise ValueError(f"work_id 不属于这个库：{work_id}")

    if identifier is None:
        scheme = _SOURCE_IDENTIFIER_SCHEME[source]
        known = {row.scheme: row.value for row in list_identifiers(db, work_id)}
        identifier = known.get(scheme)
        if identifier is None and source == "pubmed" and known.get("doi"):
            identifier = find_pmid_by_doi(
                db, account_id=account_id, doi=known["doi"], transport=transport, resolve=resolve)
        if identifier is None:
            raise ValueError(f"work #{work_id} 没有 {scheme} 标识符，且未显式提供 identifier")

    record = lookup_record(
        db,
        account_id=account_id,
        source=source,
        identifier=identifier,
        transport=transport,
        resolve=resolve,
    )
    if record is None:
        return work

    updated = _fill_missing_fields(db, existing=work, record=record)
    record_provenance(
        db, work_id=work_id, source=source, source_id=identifier, payload=_record_to_payload(record)
    )
    return updated


def find_pmid_by_doi(db, *, account_id: int, doi: str, transport=None, resolve=default_resolve) -> str | None:
    """DOI → PMID。PubMed 里恰好一条才算数；0 条或多条都返回 `None`（宁可没有，不要认错）。"""
    connection = _find_source_connection(db, account_id=account_id, source="pubmed")
    api_key = (
        get_decrypted_secret(db, connection.id, secret_key=_connections_secret_key())
        if connection is not None
        else None
    )
    cleaned = "".join(ch for ch in doi if ch not in '[]"()')
    try:
        count, pmids = _pubmed_search_ids(
            f"{cleaned}[AID]", api_key=api_key, retmax=2, rate_limiter=_PUBMED_RATE_LIMITER,
            transport=transport, resolve=resolve)
    except PubMedError as exc:
        raise MetadataLookupFailed(f"按 DOI 查 PMID 失败：{doi}") from exc
    return pmids[0] if count == 1 and len(pmids) == 1 else None



# ── 自动：不指定来源，按固定顺序补 ───────────────────────────────────────────
#
# 照 Paperpile 的「Auto update」：同时用 PubMed / Crossref 找，找对了才写。区别是它让
# 用户在建议里挑，这里**不问人**：
#
#   1. 有 PMID（或能用 DOI 在 PubMed 里恰好查到一个 PMID）→ PubMed。摘要最全、最权威。
#   2. 否则有 DOI → Crossref。
#   3. 还是没摘要、也没落到 PubMed 的，按标题在 PubMed 找候选（最多 5 篇）：先按硬规则
#      筛掉不像的，剩下几篇里，分得出高下就取最高的；**分不出就让 AI 裁决**（设了 AI 才用，
#      裁决失败也算没裁决）；没有 AI 或 AI 不置可否，就取排序最靠前的（最可靠的第一篇）。
#
# 一律**只填空字段**（和手动补元数据同一条策略），所以对已经齐全的文献无害。

#: 标题候选取几篇。
TITLE_CANDIDATES = 5
#: 标题规范化后相似度低于它的直接剔除。
MIN_TITLE_SIMILARITY = 0.92
#: 最高分领先第二名不到这么多，就算「分不出」。
TIE_MARGIN = 5.0


def _norm_title(title: str | None) -> str:
    return slugify(title, separator="") if title and title.strip() else ""


def _first_family(authors) -> str:
    for person in authors:
        name = person.family or person.literal
        if name:
            return slugify(name, separator="")
    return ""


def score_candidate(work: WorkDTO, known_doi: str | None, candidate: Record) -> float | None:
    """一个候选有多像这条文献；**不像就返回 `None`**（硬规则，不进排序）。

    硬规则：标题规范化后相似度 ≥ `MIN_TITLE_SIMILARITY`；两边都有年份时相差不超过 1
    （预印本到正式发表常差一年）；两边都有 DOI 时必须相同（不同 DOI 就是不同的文章）。
    加分：标题完全一致、年份相同、第一作者姓相同、DOI 相同。
    """
    wanted, got = _norm_title(work.title), _norm_title(candidate.title)
    if not wanted or not got:
        return None
    similarity = difflib.SequenceMatcher(None, wanted, got).ratio()
    if similarity < MIN_TITLE_SIMILARITY:
        return None
    if work.year is not None and candidate.year is not None and abs(work.year - candidate.year) > 1:
        return None
    if known_doi and candidate.doi and known_doi.lower() != candidate.doi.lower():
        return None
    score = similarity * 100
    if work.year is not None and work.year == candidate.year:
        score += 10
    mine, theirs = _first_family(work.authors), _first_family(candidate.authors)
    if mine and mine == theirs:
        score += 10
    if known_doi and candidate.doi and known_doi.lower() == candidate.doi.lower():
        score += 20
    return score


def _pick_by_title(
    db, *, account_id: int, work: WorkDTO, known_doi: str | None, judge: Judge | None,
    transport, resolve,
) -> tuple[str, Record] | None:
    """按标题在 PubMed 找候选并选一篇；一篇都不像返回 `None`。"""
    if not (work.title and work.title.strip()):
        return None
    connection = _find_source_connection(db, account_id=account_id, source="pubmed")
    api_key = (
        get_decrypted_secret(db, connection.id, secret_key=_connections_secret_key())
        if connection is not None
        else None
    )
    try:
        _count, pmids = _pubmed_search_ids(
            _pubmed_title_term(work.title), api_key=api_key, retmax=TITLE_CANDIDATES,
            sort="relevance", rate_limiter=_PUBMED_RATE_LIMITER, transport=transport, resolve=resolve,
        )
    except PubMedError as exc:
        raise MetadataLookupFailed(f"按标题查 PubMed 失败：{work.title[:40]}") from exc
    if not pmids:
        return None
    records = fetch_records_by_pmids(
        db, account_id=account_id, pmids=pmids, transport=transport, resolve=resolve
    )
    scored: list[tuple[float, str, Record]] = []
    for pmid in pmids:  # 保持 PubMed 的相关度次序：同分时靠前的排前面（sorted 是稳定的）
        record = records.get(pmid)
        score = score_candidate(work, known_doi, record) if record else None
        if score is not None:
            scored.append((score, pmid, record))
    if not scored:
        return None
    scored.sort(key=lambda item: -item[0])
    chosen = scored[0]
    tied = [item for item in scored if scored[0][0] - item[0] < TIE_MARGIN]
    if len(tied) > 1 and judge is not None:
        known = Record(item_type=work.item_type, title=work.title, authors=tuple(work.authors),
                       year=work.year, container_title=work.container_title, doi=known_doi)
        picked = judge(known, [item[2] for item in tied])
        if picked is not None:
            chosen = tied[picked]
    return chosen[1], chosen[2]


def _attach_identifiers(db, *, library_id: int, work_id: int, record: Record, pmid: str | None) -> None:
    """把查到的 PMID / DOI 挂到这条文献上。已被别的文献占用就算了——这里是顺手补，
    不是合并，不能因此失败。"""
    for scheme, value in (("pmid", pmid), ("doi", record.doi)):
        if not value:
            continue
        try:
            add_identifier(db, library_id=library_id, work_id=work_id, scheme=scheme, value=value)
        except AppError:
            continue


def _fill_from(db, *, work: WorkDTO, record: Record, source: str, source_id: str) -> WorkDTO:
    updated = _fill_missing_fields(db, existing=work, record=record)
    record_provenance(
        db, work_id=work.id, source=source, source_id=source_id, payload=_record_to_payload(record)
    )
    return updated


def _refresh_auto(
    db, *, account_id: int, library_id: int, work_id: int, judge: Judge | None, transport, resolve,
) -> WorkDTO:
    work = get_work(db, work_id)
    if work.library_id != library_id:
        raise ValueError(f"work_id 不属于这个库：{work_id}")
    known = {row.scheme: row.value for row in list_identifiers(db, work_id)}
    pmid, doi = known.get("pmid"), known.get("doi")
    if pmid is None and doi:
        pmid = find_pmid_by_doi(db, account_id=account_id, doi=doi, transport=transport, resolve=resolve)

    got_pubmed = False
    if pmid:
        record = lookup_record(db, account_id=account_id, source="pubmed", identifier=pmid,
                               transport=transport, resolve=resolve)
        if record is not None:
            got_pubmed = True
            work = _fill_from(db, work=work, record=record, source="pubmed", source_id=pmid)
            _attach_identifiers(db, library_id=library_id, work_id=work_id, record=record, pmid=pmid)
    if not got_pubmed and doi:
        record = lookup_record(db, account_id=account_id, source="crossref", identifier=doi,
                               transport=transport, resolve=resolve)
        if record is not None:
            work = _fill_from(db, work=work, record=record, source="crossref", source_id=doi)

    if not got_pubmed and (_is_empty(work.abstract) or not (pmid or doi)):
        picked = _pick_by_title(db, account_id=account_id, work=work, known_doi=doi, judge=judge,
                                transport=transport, resolve=resolve)
        if picked is not None:
            picked_pmid, record = picked
            work = _fill_from(db, work=work, record=record, source="pubmed", source_id=picked_pmid)
            _attach_identifiers(db, library_id=library_id, work_id=work_id, record=record, pmid=picked_pmid)
    return work


JOB_KIND_BULK_REFRESH_METADATA = "metadata_lookup_batch"
#: 这个 kind 的状态机。**导出**给 `app/worker/registry` 用——那张表里不许手抄
#: 一份（抄歪的那次没人会发现）。
#:
#: 形状和 `features/organizing` 的 `_PARENT_TRANSITIONS` 一样（不能跨 feature
#: import，各自声明）：每篇查询本身是同步完成的，没有需要单独追踪的子状态机，
#: 不是 `features/fulltext` 那种"长流程批量"。
BULK_REFRESH_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}


@dataclass(frozen=True)
class BulkRefreshOutcome:
    work_id: int
    status: str  # "done" | "failed"
    reason: str | None = None


@dataclass(frozen=True)
class BulkRefreshResult:
    job: JobDTO
    outcomes: tuple[BulkRefreshOutcome, ...]


def enqueue_bulk_refresh_metadata(
    db,
    *,
    account_id: int,
    library_id: int,
    source: str,
    work_ids: Sequence[int],
) -> JobDTO:
    """排一条批量补元数据的任务，**立刻返回**，由 `app/worker/` 跑。

    形状照 `features.ai_enrichment.enqueue_bulk_review`（全站第一条这么做的路径）：

    ★ **一次性校验留在这个请求里做**（`_validate_source`）。排进队列再在十分钟后
      失败的话，用户看到的是一个莫名其妙失败的任务，而病根是他漏选了来源。
      逐篇才会发现的错（这篇没有 DOI、Crossref 查不到）仍然是逐条 failed outcome，
      那是 `run_bulk_refresh_job` 的事。

    ★ **`counts` 在排队的那一刻就写好 `total`**，done/failed 是 0。页面读
      counts 算进度，而"总共几篇"在排队时就是已知的——等 worker 跑起来才写的话，
      队列里那段时间进度条没有分母。

    ★ **为什么它不再同步跑**：一篇查询带着 PubMed 那 0.34s 的限流，选 50 篇就是
      十几秒，而这十几秒整段攥着 SQLite 的写锁（§12.2）——web 进程那边用户点任何
      要写库的东西都卡住。2026-10-24 之前全站没有 worker，所以只能同步 +
      在调用方加一个篇数上限；现在有 worker 了，上限跟着这一步一起去掉。
    """
    if source not in REFRESH_SOURCES:
        raise ValueError(f"不认识的来源：{source!r}（支持：{sorted(REFRESH_SOURCES)}）")
    job = create_job(
        db, account_id=account_id, kind=JOB_KIND_BULK_REFRESH_METADATA, library_id=library_id,
        counts={"total": len(work_ids), "done": 0, "failed": 0},
        payload={"source": source, "work_ids": [int(work_id) for work_id in work_ids]},
    )
    db.commit()
    wake_worker()
    return job


def run_bulk_refresh_job(
    db, job: JobDTO, *, judge: Judge | None = None, transport=None, resolve=default_resolve
) -> BulkRefreshResult:
    """worker 的 handler：把排队好的那条批量补元数据跑完。

    进来的时候 `job` 已经是 `running` 了（`claim_next_job` 抢的时候就改了），
    参数在 `job.payload` 里（`enqueue_bulk_refresh_metadata` 放进去的）。

    批量版 `refresh_work_metadata`——单个失败隔离，不中断其余项：没有对应 scheme
    标识符、外部查询失败、**或者这篇文献已经不在了**的，各记一条失败 outcome，
    这里只是把"抛异常"改成"记一条 failed outcome 接着查下一篇"。

    ★★ **catch 的是 `(AppError, ValueError)`，比同步那版宽，而这是排队化逼出来的。**
      同步版本只接 `(ValueError, MetadataLookupFailed)`，因为在**一个请求里**跑完
      时"这批文献还在不在"根本不是个问题。排队之后多了一个时间窗：**排队到真跑
      之间，文献可以被软删、被 purge、被合并掉**，于是 `refresh_work_metadata`
      第一行的 `get_work` 抛 `WorkNotFound`——它继承 `NotFound`/`AppError`，
      **不是** `ValueError`，于是会穿过逐篇隔离、把整条 job 炸掉：50 篇里第 3 篇
      被删了，后面 47 篇一篇都不跑，而 job 的 reason 是一句 `文献不存在：927`。
      这个缺陷是 2026-10-29 的实跑抓到的（探针自己把文献 purge 了，而 worker 还
      没轮到它）。`run_bulk_review_job` 接的就是 `(AppError, ValueError)`——
      **worker handler 的 catch 宽度和同步函数不是一个问题。**

    ★ **它自己把父 job 收到终态**（有失败就是 `failed`），不交给 worker 兜底——
      worker 只知道"handler 没抛异常"，而"50 篇里 3 篇失败"这个结论只有这里算得出来。

    ★ **每篇 commit 一次**（§12.2）。一次查询带着限流是零点几到几秒，攥着写事务
      进去的话 web 进程那边用户点任何要写库的东西都卡住；顺带让 `counts` 的进度
      **边跑边可见**，而不是跑完才一次性出现。
    """
    payload = job.payload or {}
    source = payload["source"]
    work_ids = [int(work_id) for work_id in payload.get("work_ids", [])]
    account_id = job.account_id
    library_id = job.library_id
    assert library_id is not None, "批量补元数据的 job 一定带 library_id"

    #: ★ 这里**刻意不再调 `_validate_source`**：`refresh_work_metadata` 第一行就
    #: 调它，所以「有哪些来源」这个判据在这条路上已经有住处了。在这儿再调一遍
    #: 是同一个判据的第三份（enqueue 那一份答的是**另一个**问题——"什么时候报"，
    #: 它让坏来源在请求里就被拒掉、不留下一条莫名其妙失败的 job）。
    #: 真有一条 payload 带着坏来源进来（手改过的、或者旧版本留下的），每篇会各记
    #: 一条 failed outcome，父 job 收成 `failed`——结果一样，而判据只有一处。
    total = len(work_ids)

    outcomes: list[BulkRefreshOutcome] = []
    done = 0
    failed = 0
    for work_id in work_ids:
        try:
            refresh_work_metadata(
                db,
                account_id=account_id,
                library_id=library_id,
                work_id=work_id,
                source=source,
                judge=judge,
                transport=transport,
                resolve=resolve,
            )
        except (AppError, ValueError) as exc:
            failed += 1
            outcomes.append(BulkRefreshOutcome(work_id=work_id, status="failed", reason=str(exc)))
        else:
            done += 1
            outcomes.append(BulkRefreshOutcome(work_id=work_id, status="done"))
        update_counts(db, job.id, {"total": total, "done": done, "failed": failed})
        # ★ 每篇一 commit：放锁（§12.2）+ 让进度边跑边可见
        db.commit()

    final_status = "failed" if failed else "succeeded"
    job = transition(db, job.id, final_status, allowed=BULK_REFRESH_TRANSITIONS)
    return BulkRefreshResult(job=job, outcomes=tuple(outcomes))
