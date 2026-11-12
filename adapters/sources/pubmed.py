"""PubMed（NCBI E-utilities `esummary`）的查询适配器：给一个 PMID，查回标准化
的 `caps.bibformats.Record`。

用 `esummary.fcgi` 而不是 `efetch.fcgi`，是因为前者直接给 JSON（`retmode=json`），
不需要在这个适配器里再引入一个 XML 解析依赖；代价是 `esummary` 给的字段比
`efetch` 的完整 XML 记录少（比如作者名只有缩写形式、没有完整的结构化摘要文本），
这个取舍记在本模块 README 的裁剪范围里。

和 `adapters/sources/crossref.py` 一样复用 `Record` 当返回类型，理由同那边的
docstring。真正的 HTTP 请求全部走 `caps/httpfetch.fetch()`。
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from typing import Any

from caps.bibformats import Person, Record
from caps.httpfetch import HttpFetchError, RateLimiter, default_resolve, fetch
from caps.probe import ProbeResult, fail, ok

BASE_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
_ESEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
_EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"

#: efetch 一次能吃多少个 id。NCBI 的建议上限是 200（再多要改用 POST + history
#: server）。849 个 PMID 因此是 5 次请求、约 2 秒，而逐个 esummary 是 849 次
#: 请求 × 0.34s 限流 ≈ 5 分钟。
EFETCH_BATCH_SIZE = 200

# "测连接"用的探测 PMID：选一条确定稳定存在的老记录，只是为了验证能不能
# 查通，不关心查到的具体内容。
_PROBE_PMID = "30049270"

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}  # fmt: skip

_DOI_PREFIX_RE = re.compile(r"^doi:\s*", re.IGNORECASE)


class PubMedError(Exception):
    """esummary 返回了非预期的错误状态码/响应体，或者 `caps/httpfetch` 本身
    传输失败。"""


def lookup_by_pmid(
    pmid: str,
    *,
    api_key: str | None = None,
    rate_limiter: RateLimiter | None = None,
    transport=None,
    resolve=default_resolve,
) -> Record | None:
    """查一个 PMID。查不到时返回 `None`，不是异常——理由和
    `adapters/sources/crossref.lookup_by_doi` 一致。

    `esummary` 对查不到的 uid 不会用 HTTP 404 表示，而是在响应体里把它放进
    `result.uids` 之外、或者给它一个带 `error` 字段的条目，所以"查不到"这个
    判断要解析响应体才能做，不能只看状态码。

    `api_key` 对应 NCBI 的 API key（没有 key 限速更严），来自调用方从
    `domain/connections` 读出来的配置，本模块不知道它从哪来。

    `resolve`/`transport` 原样转发给 `caps/httpfetch.fetch()`，是测试钩子，
    理由同 `adapters/sources/crossref.lookup_by_doi` 的同名参数说明。
    """
    params = {"db": "pubmed", "id": pmid, "retmode": "json"}
    if api_key:
        params["api_key"] = api_key
    try:
        result = fetch(
            BASE_URL, params=params, rate_limiter=rate_limiter, transport=transport, resolve=resolve
        )
    except HttpFetchError as exc:
        raise PubMedError(f"查询 PubMed 失败：{pmid}") from exc

    if result.status_code >= 400:
        raise PubMedError(f"PubMed 返回 {result.status_code}：{pmid}")

    payload = json.loads(result.content)
    outer_result = payload.get("result")
    if not isinstance(outer_result, dict):
        raise PubMedError(f"PubMed 响应里没有 result 字段：{pmid}")

    uids = outer_result.get("uids") or []
    if pmid not in uids:
        return None

    summary = outer_result.get(pmid)
    if not isinstance(summary, dict) or "error" in summary:
        return None

    return _record_from_summary(summary)


def search(
    term: str,
    *,
    api_key: str | None = None,
    mindate: str | None = None,
    maxdate: str | None = None,
    retmax: int = 20,
    sort: str | None = None,
    rate_limiter: RateLimiter | None = None,
    transport=None,
    resolve=default_resolve,
) -> list[tuple[str, Record]]:
    """按关键词搜索（`features/discovery` 用，不是 `features/metadata_lookup`
    的单条查找）。分两步：`esearch.fcgi` 按 `term` 查出匹配的 PMID 列表，
    再用 `esummary.fcgi` 批量查这批 PMID 的摘要（一次请求、逗号拼接 id，
    不是逐个调 `lookup_by_pmid`——避免对一次搜索发出 N+1 次请求）。返回
    `(pmid, Record)` 的列表。

    `mindate`/`maxdate` 要求 PubMed 的日期格式 `"YYYY/MM/DD"`，对应
    `datetype=pdat`（按发表日期筛，不是按收录日期）——这两个参数的计算
    （`lookback_days` 怎么换算成具体日期）是调用方的职责。

    固定只取 `esearch` 第一页最多 `retmax` 条，不翻页，理由同
    `adapters.sources.crossref.search` 的同名参数说明。

    ★ `sort` **默认不传**，而 E-utilities 不传时的排序是**最新优先**，不是
    相关度——PubMed 网页上那个 "Best Match" 是网页自己的默认，API 没有。
    2026-10-28 实测同一个 term：不传 sort 回的是 ['42947251', '42947225', ...]
    （全是最新的 PMID），`sort="relevance"` 回的是 ['24493463', '34239348', ...]，
    两批毫不相干。所以"按标题找回那一篇"**必须显式传 `sort="relevance"`**，
    而 `features/discovery` 要的正是"最近有什么新东西"，它不传、行为不变。
    """
    total, pmids = search_ids(
        term,
        api_key=api_key,
        mindate=mindate,
        maxdate=maxdate,
        retmax=retmax,
        sort=sort,
        rate_limiter=rate_limiter,
        transport=transport,
        resolve=resolve,
    )
    del total  # `search()` 的调用方要的是记录，不是"一共多少条"
    if not pmids:
        return []
    return _fetch_summaries(
        pmids, api_key=api_key, rate_limiter=rate_limiter, transport=transport, resolve=resolve
    )


def title_term(title: str) -> str:
    """把一条标题拼成"在 Title 字段里找这一篇"的 PubMed 检索式。

    ★ **故意不加引号。** 2026-10-28 实测，整条标题加引号反而命中 0 条
    （长短语不在 PubMed 的短语索引里，`quotedphrasesnotfound` 就是为此而设）；
    不加引号时 PubMed 把实词在 Title 字段里 AND 起来（停用词 of/the/in 它自己
    忽略），一条完整标题几乎必然唯一命中：

        Assessment of the Spatial Distribution ... Tomography[Title]  → count=1

    而且它**错了就是空，不是给你一篇别的**——把其中一个词改掉再查，回的是
    "No items found." 而不是某篇相近的文章。这正是"要的是确定的那一篇、不是
    搜索"所需要的失败方式。

    方括号/圆括号/引号是 PubMed 的检索语法字符，标题里带它们会把检索式弄坏
    （而弄坏之后多半是静悄悄回 0 条），所以这里**去掉**而不是转义——PubMed
    没有定义转义写法。
    """
    cleaned = "".join(" " if ch in '[]()"' else ch for ch in title)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        raise PubMedError("标题去掉检索语法字符之后是空的，没法拼检索式")
    return f"{cleaned}[Title]"


def lookup_by_pmids(
    pmids: Sequence[str],
    *,
    api_key: str | None = None,
    rate_limiter: RateLimiter | None = None,
    transport=None,
    resolve=default_resolve,
) -> dict[str, Record]:
    """一批 PMID 一次取回，返回 `{pmid: Record}`。查不到的 PMID **不在返回的
    字典里**（和 `lookup_by_pmid` 返回 `None` 是同一个意思，只是批量版用"键不
    存在"表达）。

    和 `lookup_by_pmid` 的两个区别，都是刻意的：

    1. **走 `efetch` 而不是 `esummary`，所以有摘要。** esummary 的响应里根本
       没有 abstract 字段（实测），所以这个项目此前从 PubMed 导进来的记录
       **一条摘要都没有**。
    2. **一次 200 个 id。** 逐个查 849 条要 ≈5 分钟（0.34s/请求的限流），批量
       是 5 次请求。

    efetch **没有 JSON 模式**——`retmode=json` 不报错，回的是一行纯 PMID
    文本（实测），比报错更坏。所以这里只能 XML。
    """
    ordered = [str(pmid).strip() for pmid in pmids if str(pmid).strip()]
    out: dict[str, Record] = {}
    for start in range(0, len(ordered), EFETCH_BATCH_SIZE):
        chunk = ordered[start : start + EFETCH_BATCH_SIZE]
        params = {"db": "pubmed", "id": ",".join(chunk), "retmode": "xml"}
        if api_key:
            params["api_key"] = api_key
        try:
            result = fetch(
                _EFETCH_URL,
                params=params,
                rate_limiter=rate_limiter,
                transport=transport,
                resolve=resolve,
            )
        except HttpFetchError as exc:
            raise PubMedError(f"批量查询 PubMed 失败：{len(chunk)} 个 PMID") from exc
        if result.status_code >= 400:
            raise PubMedError(f"PubMed 返回 {result.status_code}：{len(chunk)} 个 PMID")
        try:
            root = ET.fromstring(result.content)
        except ET.ParseError as exc:
            raise PubMedError(f"PubMed efetch 的 XML 解析不了：{exc}") from exc
        #: ★ **两种顶层节点都要遍历。** efetch 的响应里有两种记录：
        #: `<PubmedArticle>`（期刊论文）和 `<PubmedBookArticle>`（书/书章节，
        #: 比如 StatPearls 那一大批）。2026-10-28 灌用户那 834 个 PMID 时，
        #: 30725641（StatPearls「Lewy Bodies」）就是这么丢的——只遍历
        #: `./PubmedArticle` 的话，书章节**静悄悄不在结果里**，而调用方看到的是
        #: 「这个 PMID 查不到」，和真的查不到长得一模一样。
        for article in root.findall("./PubmedArticle"):
            record = _record_from_article(article)
            if record is not None and record.pmid:
                out[record.pmid] = record
        for book in root.findall("./PubmedBookArticle"):
            record = _record_from_book(book)
            if record is not None and record.pmid:
                out[record.pmid] = record
    return out


def _record_from_article(article: ET.Element) -> Record | None:
    """一条 `<PubmedArticle>` → Record。

    ★ **所有路径都是锚定的（`./`），一个 `.//` 都没有。** 这条 XML 里带着
    整份参考文献列表，`.//ArticleId` 会把参考文献里几十个别人的 DOI 和 PMID
    一起捞上来——第一版 dump 就是这么打出几十个无关 DOI 的。同一个形状今天
    第四次了（`-k rename`、`.library-sidebar {`、八空格缩进的锚点）。
    """
    citation = article.find("./MedlineCitation")
    if citation is None:
        return None
    pmid = (citation.findtext("./PMID") or "").strip() or None
    art = citation.find("./Article")
    if art is None or pmid is None:
        return None

    title_el = art.find("./ArticleTitle")
    # 标题里可能有 <i>/<sup> 这类行内标记，itertext 把文字拼回来（findtext
    # 只给第一个子元素之前的那一段）。
    title = "".join(title_el.itertext()).strip() if title_el is not None else None

    year, month, day = _pubdate_from_xml(art.find("./Journal/JournalIssue/PubDate"))

    # ELocationID 的顺序不固定（实测有 pii 在前的也有 doi 在前的），所以按
    # EIdType 取，不按位置。
    elocations = {e.get("EIdType"): (e.text or "").strip() for e in art.findall("./ELocationID")}
    ids = {
        e.get("IdType"): (e.text or "").strip()
        for e in article.findall("./PubmedData/ArticleIdList/ArticleId")
    }
    doi = ids.get("doi") or elocations.get("doi") or None

    pages = (art.findtext("./Pagination/MedlinePgn") or "").strip() or None
    if pages is None:
        # 只有纯数字的 pii 才当文章号用：`S1568-1637(23)00021-1` 这种 pii 不是
        # 页码，写进 pages 里会出现在每一条引用的末尾。
        pii = elocations.get("pii") or ""
        if pii.isdigit():
            pages = pii

    abstract_parts = []
    for node in art.findall("./Abstract/AbstractText"):
        text = "".join(node.itertext()).strip()
        if not text:
            continue
        label = (node.get("Label") or "").strip()
        abstract_parts.append(f"{label}: {text}" if label else text)

    # `container_title` 放**全称**，这是刻意和 `_record_from_summary` 保持一致
    # （它也放 fulljournalname）——同一个数据源两条路显示出两种期刊名就是
    # "一个问题两个答案"。注意这和 `Record` 的 docstring（短名在
    # container_title、全称在 container_title_full）是冲突的，那是个存量问题，
    # 要改就得两条路一起改并同步 caps/citation 的渲染，不在这一轮。
    return Record(
        item_type="journal_article",
        title=title,
        authors=tuple(_person_from_xml_author(a) for a in art.findall("./AuthorList/Author")),
        year=year,
        month=month,
        day=day,
        container_title=(art.findtext("./Journal/Title") or "").strip()
        or (art.findtext("./Journal/ISOAbbreviation") or "").strip()
        or None,
        volume=(art.findtext("./Journal/JournalIssue/Volume") or "").strip() or None,
        issue=(art.findtext("./Journal/JournalIssue/Issue") or "").strip() or None,
        pages=pages,
        doi=doi,
        pmid=pmid,
        issn=(art.findtext("./Journal/ISSN") or "").strip() or None,
        abstract="\n\n".join(abstract_parts) or None,
        language=(art.findtext("./Language") or "").strip() or None,
    )


def _record_from_book(entry: ET.Element) -> Record | None:
    """一条 `<PubmedBookArticle>` → Record（书章节）。

    形状和 `<PubmedArticle>` **完全不一样**，所以这是单独一个函数而不是在那个
    上面加分支：书的树是 `BookDocument/Book/...`，没有 `MedlineCitation`、
    没有 `Journal`、没有卷期页。实测（PMID 30725641）：

        <PubmedBookArticle><BookDocument>
          <PMID>30725641</PMID>
          <ArticleIdList><ArticleId IdType="bookaccession">NBK536956</ArticleId></ArticleIdList>
          <Book><Publisher><PublisherName>StatPearls Publishing</PublisherName></Publisher>
                <BookTitle>StatPearls</BookTitle><PubDate><Year>2023</Year>…</PubDate></Book>
          <ArticleTitle>Lewy Bodies</ArticleTitle>
          <AuthorList><Author><LastName>Rocha Cabrero</LastName>…
          <Abstract><AbstractText>…</AbstractText></Abstract>
          <ReferenceList>…</ReferenceList>      ← ★ 别人的 ArticleId 全在这里
        </BookDocument></PubmedBookArticle>

    ★ **路径一律锚定（`./`），一个 `.//` 都没有**，理由和 `_record_from_article`
    一样而且更要紧：`<ReferenceList>` 里是几十条参考文献，每条都带自己的
    `ArticleId`（别人的 pmid/pmc）。`.//ArticleId` 会把它们当成这一条的标识符。

    **`item_type="book_chapter"`**：StatPearls 这种是一本书里的一章——
    `ArticleTitle` 是章名、`BookTitle` 是书名，正好对上 `container_title` 的含义
    （"这条记录属于哪个容器"）。记成 `book` 的话章名会被当成书名。
    """
    doc = entry.find("./BookDocument")
    if doc is None:
        return None
    pmid = (doc.findtext("./PMID") or "").strip() or None
    if pmid is None:
        return None

    def _text(el: ET.Element | None) -> str | None:
        #: 标题里可能有 `<i>`/`<sup>` 这类行内标记，`itertext` 把文字拼回来
        #: （`findtext` 只给第一个子元素之前的那一段）。
        return "".join(el.itertext()).strip() or None if el is not None else None

    chapter = _text(doc.find("./ArticleTitle"))
    book_title = _text(doc.find("./Book/BookTitle"))
    #: 有章名 → 章名是标题、书名是容器；没章名（整本书作为一条记录）→ 书名就是
    #: 标题，容器留空。没有这个分支的话，整本书那种会变成一条没有标题的空壳。
    title, container = (chapter, book_title) if chapter else (book_title, None)

    year, month, day = _pubdate_from_xml(doc.find("./Book/PubDate"))
    if year is None:
        #: 有些条目只有 `ContributionDate`（这一章什么时候写的）。
        year, month, day = _pubdate_from_xml(doc.find("./ContributionDate"))

    ids = {
        e.get("IdType"): (e.text or "").strip()
        for e in doc.findall("./ArticleIdList/ArticleId")
    }

    abstract_parts = []
    for node in doc.findall("./Abstract/AbstractText"):
        text = "".join(node.itertext()).strip()
        if not text:
            continue
        label = (node.get("Label") or "").strip()
        abstract_parts.append(f"{label}: {text}" if label else text)

    return Record(
        item_type="book_chapter",
        title=title,
        authors=tuple(_person_from_xml_author(a) for a in doc.findall("./AuthorList/Author")),
        year=year,
        month=month,
        day=day,
        #: 章名在 title，书名在 container_title——和期刊论文那条路一个含义。
        container_title=container,
        publisher=(doc.findtext("./Book/Publisher/PublisherName") or "").strip() or None,
        doi=ids.get("doi") or None,
        pmid=pmid,
        abstract="\n\n".join(abstract_parts) or None,
        language=(doc.findtext("./Language") or "").strip() or None,
    )


def _person_from_xml_author(author: ET.Element) -> Person:
    """efetch 的作者是**拆开**的（`LastName` + `ForeName`），所以这里能拿到
    全名；esummary 只给 `"Burillo J"` 那种缩写串，名字的全称在那条路上是丢掉
    的（实测：XML 给 ForeName='Jesús'，esummary 给 name='Burillo J'）。"""
    collective = (author.findtext("./CollectiveName") or "").strip()
    if collective:
        return Person(literal=collective)
    family = (author.findtext("./LastName") or "").strip() or None
    given = (author.findtext("./ForeName") or "").strip() or None
    if family is None and given is None:
        # 既没有姓也没有名，退回首字母缩写，总比丢掉这个作者好。
        initials = (author.findtext("./Initials") or "").strip()
        return Person(literal=initials) if initials else Person()
    return Person(family=family, given=given)


def _pubdate_from_xml(pubdate: ET.Element | None) -> tuple[int | None, int | None, int | None]:
    """`<PubDate>` → (年, 月, 日)。两种形态都要认：结构化的
    `Year/Month/Day`（Month 可能是 'May' 也可能是 '05'），以及只有一个
    `MedlineDate` 自由文本的那种（'2021 May-Jun'）——后者交给
    `_parse_pubdate`，和 esummary 那条路共用同一个解析。
    """
    if pubdate is None:
        return None, None, None
    medline_date = (pubdate.findtext("./MedlineDate") or "").strip()
    if medline_date:
        return _parse_pubdate(medline_date)

    raw_year = (pubdate.findtext("./Year") or "").strip()
    year = int(raw_year) if raw_year.isdigit() else None

    raw_month = (pubdate.findtext("./Month") or "").strip()
    month = None
    if raw_month.isdigit():
        month = int(raw_month)
    elif raw_month[:3].lower() in _MONTHS:
        month = _MONTHS[raw_month[:3].lower()]

    raw_day = (pubdate.findtext("./Day") or "").strip()
    day = int(raw_day) if raw_day.isdigit() else None
    return year, month, day


def search_ids(
    term: str,
    *,
    api_key: str | None = None,
    mindate: str | None = None,
    maxdate: str | None = None,
    retmax: int = 20,
    sort: str | None = None,
    rate_limiter: RateLimiter | None = None,
    transport=None,
    resolve=default_resolve,
) -> tuple[int, list[str]]:
    """只跑 `esearch` 那一步，返回 `(命中总数, 这一页的 PMID 列表)`。

    `search()` 自己也走这里，所以"怎么拼 esearch 的参数、怎么认它的响应"
    只有一个住处。

    单独公开它的理由是**命中总数**：`search()` 只还记录，命中 2 条和命中两万
    条在它的返回值里长得一模一样。而"按标题找回那一篇"的调用方需要知道这个
    数——第一条是从几条里挑出来的，决定了这个结果有多可信。
    """
    params = {"db": "pubmed", "term": term, "retmode": "json", "retmax": str(retmax)}
    if sort:
        params["sort"] = sort
    if mindate or maxdate:
        params["datetype"] = "pdat"
    if mindate:
        params["mindate"] = mindate
    if maxdate:
        params["maxdate"] = maxdate
    if api_key:
        params["api_key"] = api_key
    try:
        result = fetch(
            _ESEARCH_URL, params=params, rate_limiter=rate_limiter, transport=transport, resolve=resolve
        )
    except HttpFetchError as exc:
        raise PubMedError(f"搜索 PubMed 失败：{term}") from exc

    if result.status_code >= 400:
        raise PubMedError(f"PubMed 返回 {result.status_code}：{term}")

    payload = json.loads(result.content)
    esearch_result = payload.get("esearchresult")
    if not isinstance(esearch_result, dict):
        raise PubMedError(f"PubMed esearch 响应里没有 esearchresult 字段：{term}")

    pmids = [str(x) for x in (esearch_result.get("idlist") or [])]
    # `count` 是字符串（"20567"），而且**可能缺**——缺的时候退回这一页的条数，
    # 不编一个 0：0 的意思是"没找到"，而我们手里明明有 id。
    raw_count = esearch_result.get("count")
    try:
        total = int(raw_count)
    except (TypeError, ValueError):
        total = len(pmids)
    return total, pmids


def _fetch_summaries(
    pmids: list[str],
    *,
    api_key: str | None,
    rate_limiter: RateLimiter | None,
    transport,
    resolve,
) -> list[tuple[str, Record]]:
    params = {"db": "pubmed", "id": ",".join(pmids), "retmode": "json"}
    if api_key:
        params["api_key"] = api_key
    try:
        result = fetch(
            BASE_URL, params=params, rate_limiter=rate_limiter, transport=transport, resolve=resolve
        )
    except HttpFetchError as exc:
        raise PubMedError(f"批量查询 PubMed 摘要失败：{pmids}") from exc

    if result.status_code >= 400:
        raise PubMedError(f"PubMed 返回 {result.status_code}")

    payload = json.loads(result.content)
    outer_result = payload.get("result")
    if not isinstance(outer_result, dict):
        raise PubMedError("PubMed esummary 响应里没有 result 字段")

    results = []
    for pmid in outer_result.get("uids") or []:
        summary = outer_result.get(pmid)
        if not isinstance(summary, dict) or "error" in summary:
            continue
        results.append((pmid, _record_from_summary(summary)))
    return results


def _record_from_summary(summary: dict) -> Record:
    year, month, day = _parse_pubdate(summary.get("pubdate"))
    doi = _extract_doi(summary.get("elocationid"))

    return Record(
        item_type="journal_article",
        title=summary.get("title") or None,
        authors=tuple(_person_from_author(a) for a in summary.get("authors") or []),
        year=year,
        month=month,
        day=day,
        container_title=summary.get("fulljournalname") or summary.get("source") or None,
        volume=summary.get("volume") or None,
        issue=summary.get("issue") or None,
        pages=summary.get("pages") or None,
        doi=doi,
        pmid=summary.get("uid") or None,
    )


def _person_from_author(author: dict) -> Person:
    # esummary 给的作者名是 "Smith JA" 这种"姓 + 名字缩写"格式，没有逗号分隔，
    # 没法像 caps.bibformats.parse_person 那样可靠拆成 family/given（那个函数
    # 假设"最后一个词是姓"，用在这里会把姓和缩写拆反）。诚实地整段放进
    # literal，不猜——和 Record.Person 文档里"拆不开就用 literal"的约定一致。
    name = author.get("name") or ""
    return Person(literal=name)


def _parse_pubdate(pubdate: str | None) -> tuple[int | None, int | None, int | None]:
    """`pubdate` 形如 `"2019 Jan 15"` / `"2019 Jan"` / `"2019"` / `"2019 Jan-Feb"`
    （季刊/双月刊常见跨月写法，这里只取起始月）。"""
    if not pubdate:
        return None, None, None
    tokens = pubdate.split()
    year = int(tokens[0]) if tokens and tokens[0].isdigit() else None
    month = None
    day = None
    if len(tokens) > 1:
        month_token = tokens[1].split("-")[0].lower()[:3]
        month = _MONTHS.get(month_token)
    if len(tokens) > 2 and tokens[2].isdigit():
        day = int(tokens[2])
    return year, month, day


def _extract_doi(elocationid: str | None) -> str | None:
    """`elocationid` 形如 `"doi: 10.1038/s41586-019-1234-5"`；有些记录是别的
    标识符类型（比如 `"pii: S0140..."`），不是 DOI 的一律忽略。"""
    if not elocationid:
        return None
    if not elocationid.lower().startswith("doi"):
        return None
    return _DOI_PREFIX_RE.sub("", elocationid).strip() or None


def check(
    config: Mapping[str, Any] | None,
    *,
    transport=None,
    resolve=default_resolve,
) -> ProbeResult:
    """满足 `caps.probe.CheckFn` 协议：测一次到 PubMed 的真实连通性。

    `config` 只认 `api_key`——没有 key 也能测通（只是限速更严，不是访问
    门槛），所以这个来源即使还没配凭据也应该能点"测试连接"。

    `transport`/`resolve` 是测试钩子，原样转发给 `lookup_by_pmid`，生产
    代码不传；和 `adapters.sources.crossref.check` 同一个理由，这两个额外
    的可选关键字参数不影响这个函数满足 `CheckFn` 协议。
    """
    api_key = (config or {}).get("api_key")
    try:
        record = lookup_by_pmid(_PROBE_PMID, api_key=api_key, transport=transport, resolve=resolve)
    except PubMedError as exc:
        return fail(f"查询 PubMed 失败：{exc}")
    if record is None:
        return fail(f"测试 PMID 查无结果：{_PROBE_PMID}（这不代表凭据本身有问题，可能是索引变更）")
    return ok(f"PubMed 连接正常（api_key={'已设置' if api_key else '未设置'}）", probe_pmid=_PROBE_PMID)
