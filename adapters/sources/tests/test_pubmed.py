import httpx
import pytest

from adapters.sources.pubmed import (
    EFETCH_BATCH_SIZE,
    PubMedError,
    check,
    lookup_by_pmid,
    lookup_by_pmids,
    search,
    title_term,
)
from adapters.sources.pubmed_testing import efetch_xml

_FAKE_RESOLVE = lambda host: ["130.14.29.110"]  # noqa: E731

PMID = "31234567"

PUBMED_SUMMARY = {
    "uid": PMID,
    "title": "A randomized trial of something important.",
    "authors": [{"name": "Smith JA"}, {"name": "Doe RK"}],
    "pubdate": "2019 Sep 12",
    "fulljournalname": "The New England Journal of Medicine",
    "source": "N Engl J Med",
    "volume": "381",
    "issue": "11",
    "pages": "1000-1010",
    "elocationid": "doi: 10.1056/NEJMoa1234567",
}


def _transport(status_code: int, body: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=body)

    return httpx.MockTransport(handler)


def _result_payload(summary: dict | None = None) -> dict:
    if summary is None:
        summary = PUBMED_SUMMARY
    return {"result": {"uids": [PMID], PMID: summary}}


def test_lookup_by_pmid_parses_full_record():
    transport = _transport(200, _result_payload())
    record = lookup_by_pmid(PMID, transport=transport, resolve=_FAKE_RESOLVE)

    assert record is not None
    assert record.item_type == "journal_article"
    assert record.title == "A randomized trial of something important."
    assert [a.literal for a in record.authors] == ["Smith JA", "Doe RK"]
    assert record.year == 2019
    assert record.month == 9
    assert record.day == 12
    assert record.container_title == "The New England Journal of Medicine"
    assert record.volume == "381"
    assert record.issue == "11"
    assert record.pages == "1000-1010"
    assert record.doi == "10.1056/NEJMoa1234567"
    assert record.pmid == PMID


def test_lookup_by_pmid_returns_none_when_uid_not_in_result():
    transport = _transport(200, {"result": {"uids": []}})
    record = lookup_by_pmid("99999999", transport=transport, resolve=_FAKE_RESOLVE)
    assert record is None


def test_lookup_by_pmid_returns_none_when_summary_has_error():
    payload = {"result": {"uids": [PMID], PMID: {"uid": PMID, "error": "cannot get document summary"}}}
    transport = _transport(200, payload)
    record = lookup_by_pmid(PMID, transport=transport, resolve=_FAKE_RESOLVE)
    assert record is None


def test_lookup_by_pmid_raises_on_server_error():
    transport = _transport(500, {})
    with pytest.raises(PubMedError):
        lookup_by_pmid(PMID, transport=transport, resolve=_FAKE_RESOLVE)


def test_lookup_by_pmid_missing_result_field_raises():
    transport = _transport(200, {"not_result": {}})
    with pytest.raises(PubMedError):
        lookup_by_pmid(PMID, transport=transport, resolve=_FAKE_RESOLVE)


def test_lookup_by_pmid_falls_back_to_source_when_no_fulljournalname():
    summary = {k: v for k, v in PUBMED_SUMMARY.items() if k != "fulljournalname"}
    transport = _transport(200, _result_payload(summary))
    record = lookup_by_pmid(PMID, transport=transport, resolve=_FAKE_RESOLVE)
    assert record.container_title == "N Engl J Med"


def test_lookup_by_pmid_non_doi_elocationid_ignored():
    summary = {**PUBMED_SUMMARY, "elocationid": "pii: S0140673619301543"}
    transport = _transport(200, _result_payload(summary))
    record = lookup_by_pmid(PMID, transport=transport, resolve=_FAKE_RESOLVE)
    assert record.doi is None


def test_lookup_by_pmid_pubdate_year_only():
    summary = {**PUBMED_SUMMARY, "pubdate": "2019"}
    transport = _transport(200, _result_payload(summary))
    record = lookup_by_pmid(PMID, transport=transport, resolve=_FAKE_RESOLVE)
    assert record.year == 2019
    assert record.month is None
    assert record.day is None


def test_lookup_by_pmid_pubdate_cross_month_range_takes_first_month():
    summary = {**PUBMED_SUMMARY, "pubdate": "2019 Jan-Feb"}
    transport = _transport(200, _result_payload(summary))
    record = lookup_by_pmid(PMID, transport=transport, resolve=_FAKE_RESOLVE)
    assert record.month == 1


def test_lookup_by_pmid_missing_pubdate():
    summary = {k: v for k, v in PUBMED_SUMMARY.items() if k != "pubdate"}
    transport = _transport(200, _result_payload(summary))
    record = lookup_by_pmid(PMID, transport=transport, resolve=_FAKE_RESOLVE)
    assert record.year is None


def test_lookup_by_pmid_sends_api_key_param():
    seen_params = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.update(dict(request.url.params))
        return httpx.Response(200, json=_result_payload())

    lookup_by_pmid(
        PMID, api_key="secret-key", transport=httpx.MockTransport(handler), resolve=_FAKE_RESOLVE
    )
    assert seen_params.get("api_key") == "secret-key"


def test_lookup_by_pmid_no_authors():
    summary = {k: v for k, v in PUBMED_SUMMARY.items() if k != "authors"}
    transport = _transport(200, _result_payload(summary))
    record = lookup_by_pmid(PMID, transport=transport, resolve=_FAKE_RESOLVE)
    assert record.authors == ()


_PROBE_PMID = "30049270"


def _probe_result_payload() -> dict:
    summary = {**PUBMED_SUMMARY, "uid": _PROBE_PMID}
    return {"result": {"uids": [_PROBE_PMID], _PROBE_PMID: summary}}


def test_check_ok_without_api_key():
    transport = _transport(200, _probe_result_payload())
    result = check(None, transport=transport, resolve=_FAKE_RESOLVE)
    assert result.ok is True


def test_check_ok_passes_api_key_through():
    seen_params = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.update(dict(request.url.params))
        return httpx.Response(200, json=_probe_result_payload())

    result = check(
        {"api_key": "secret-key"},
        transport=httpx.MockTransport(handler),
        resolve=_FAKE_RESOLVE,
    )
    assert result.ok is True
    assert seen_params.get("api_key") == "secret-key"


def test_check_fails_when_probe_pmid_not_found():
    transport = _transport(200, {"result": {"uids": []}})
    result = check(None, transport=transport, resolve=_FAKE_RESOLVE)
    assert result.ok is False


def test_check_fails_on_server_error():
    transport = _transport(500, {})
    result = check(None, transport=transport, resolve=_FAKE_RESOLVE)
    assert result.ok is False


# ── search ───────────────────────────────────────────────────────────────

PMID_2 = "31234568"

PUBMED_SUMMARY_2 = {**PUBMED_SUMMARY, "uid": PMID_2, "title": "A second trial."}


def _two_step_transport(esearch_body: dict, esummary_body: dict):
    """`search()` 先打 esearch.fcgi 再打 esummary.fcgi——按请求 URL 里的
    路径分发到不同的响应体，模拟这两步真实分别返回不同形状的数据。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if "esearch.fcgi" in str(request.url):
            return httpx.Response(200, json=esearch_body)
        assert "efetch.fcgi" in str(request.url), "取记录必须走带摘要的 efetch"
        result = esummary_body.get("result", {})
        return httpx.Response(200, text=efetch_xml({k: v for k, v in result.items() if k != "uids"}))

    return httpx.MockTransport(handler)


def test_search_returns_pmid_record_pairs():
    transport = _two_step_transport(
        {"esearchresult": {"idlist": [PMID]}},
        _result_payload(),
    )
    results = search("randomized trial", transport=transport, resolve=_FAKE_RESOLVE)

    assert len(results) == 1
    pmid, record = results[0]
    assert pmid == PMID
    assert record.title == "A randomized trial of something important."
    assert record.abstract, "意图判相关性要靠摘要"


def test_title_term_does_not_quote_the_title():
    """★ 承重：整条标题加引号在 PubMed 上命中 0 条（长短语不在短语索引里），
    不加引号才是把实词在 Title 字段里 AND 起来。所以这里必须没有引号。"""
    term = title_term("Assessment of the Spatial Distribution of Moisture Content")
    assert term == "Assessment of the Spatial Distribution of Moisture Content[Title]"
    assert '"' not in term


def test_title_term_drops_pubmed_syntax_characters():
    """方括号/圆括号/引号是检索语法字符，留在里面会把检索式弄坏，而弄坏之后
    PubMed 多半是静悄悄回 0 条。PubMed 没有定义转义写法，所以去掉。"""
    term = title_term('A [sic] study (part 2) of "things"')
    assert "[" not in term[: -len("[Title]")]
    assert "(" not in term and ")" not in term
    assert term.endswith("[Title]")
    assert "  " not in term, "去掉字符之后留下的连续空格要折叠掉"


def test_title_term_refuses_a_title_that_becomes_empty():
    """全是语法字符的标题拼不出检索式。空检索式发出去会命中整个 PubMed，
    然后"取第一条"就会把一篇毫不相干的文章写进库里。"""
    with pytest.raises(PubMedError):
        title_term('[]()" ')


def test_search_does_not_sort_by_default():
    """默认不传 `sort`——`features/discovery` 要的就是 E-utilities 那个
    "最新优先"的默认顺序。多传一个参数会悄悄换掉它的结果集。"""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "esearch.fcgi" in str(request.url):
            seen.append(dict(request.url.params))
            return httpx.Response(200, json={"esearchresult": {"idlist": [PMID]}})
        return httpx.Response(200, text=efetch_xml({PMID: PUBMED_SUMMARY}))

    search("randomized trial", transport=httpx.MockTransport(handler), resolve=_FAKE_RESOLVE)
    assert "sort" not in seen[0], seen[0]


def test_search_passes_sort_through_to_esearch():
    """★ 这个参数承重：E-utilities 不传 sort 时按最新排，不是按相关度
    （PubMed 网页上那个 Best Match 是网页的默认，API 没有）。"按标题找回
    那一篇"全靠它，所以它必须真的出现在 esearch 的 query 里。"""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "esearch.fcgi" in str(request.url):
            seen.append(dict(request.url.params))
            return httpx.Response(200, json={"esearchresult": {"idlist": [PMID]}})
        return httpx.Response(200, text=efetch_xml({PMID: PUBMED_SUMMARY}))

    search(
        "randomized trial",
        sort="relevance",
        transport=httpx.MockTransport(handler),
        resolve=_FAKE_RESOLVE,
    )
    assert seen[0]["sort"] == "relevance", seen[0]


def test_search_batches_multiple_pmids_in_one_esummary_call():
    esummary_payload = {
        "result": {"uids": [PMID, PMID_2], PMID: PUBMED_SUMMARY, PMID_2: PUBMED_SUMMARY_2}
    }
    transport = _two_step_transport(
        {"esearchresult": {"idlist": [PMID, PMID_2]}},
        esummary_payload,
    )
    results = search("randomized trial", transport=transport, resolve=_FAKE_RESOLVE)
    assert [pmid for pmid, _ in results] == [PMID, PMID_2]


def test_search_no_matches_returns_empty_without_esummary_call():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"esearchresult": {"idlist": []}})

    search("no matches at all", transport=httpx.MockTransport(handler), resolve=_FAKE_RESOLVE)
    assert len(calls) == 1  # 只打了 esearch，没有去打 esummary


def test_search_skips_summaries_with_error():
    esummary_payload = {
        "result": {
            "uids": [PMID, PMID_2],
            PMID: PUBMED_SUMMARY,
            PMID_2: {"uid": PMID_2, "error": "cannot get document summary"},
        }
    }
    transport = _two_step_transport({"esearchresult": {"idlist": [PMID, PMID_2]}}, esummary_payload)
    results = search("randomized trial", transport=transport, resolve=_FAKE_RESOLVE)
    assert [pmid for pmid, _ in results] == [PMID]


def test_search_raises_on_esearch_server_error():
    transport = _transport(500, {})
    with pytest.raises(PubMedError):
        search("query", transport=transport, resolve=_FAKE_RESOLVE)


def test_search_missing_esearchresult_field_raises():
    transport = _transport(200, {"not_esearchresult": {}})
    with pytest.raises(PubMedError):
        search("query", transport=transport, resolve=_FAKE_RESOLVE)


def test_search_sends_mindate_maxdate_and_api_key_params():
    seen_params = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if "esearch.fcgi" in str(request.url):
            seen_params.update(dict(request.url.params))
            return httpx.Response(200, json={"esearchresult": {"idlist": []}})
        return httpx.Response(200, json={"result": {"uids": []}})

    search(
        "query",
        api_key="secret-key",
        mindate="2026/01/01",
        maxdate="2026/01/31",
        transport=httpx.MockTransport(handler),
        resolve=_FAKE_RESOLVE,
    )
    assert seen_params.get("api_key") == "secret-key"
    assert seen_params.get("mindate") == "2026/01/01"
    assert seen_params.get("maxdate") == "2026/01/31"
    assert seen_params.get("datetype") == "pdat"


# ── lookup_by_pmids（efetch + XML）─────────────────────────────────────────

#: 真实 efetch 响应的紧凑版，每一处都对着实测形状：
#:  - `<ReferenceList>` 里带着**别人的** ArticleId（锚定路径的靶子）
#:  - 两条记录的 ELocationID 顺序相反（实测确有）
#:  - 第一条没有 MedlinePgn、pii 是纯数字的文章号；第二条 pii 不是数字
#:  - Month 一条是 'May' 一条是 '03'；第三条只有 MedlineDate
#:  - 第三条是机构作者 + 带 Label 的分段摘要
_EFETCH_XML = """<?xml version="1.0"?>
<PubmedArticleSet>
  <PubmedArticle>
    <MedlineCitation>
      <PMID>34069890</PMID>
      <Article>
        <Journal>
          <ISSN>2073-4409</ISSN>
          <Title>Cells</Title>
          <ISOAbbreviation>Cells</ISOAbbreviation>
          <JournalIssue><Volume>10</Volume><Issue>5</Issue>
            <PubDate><Year>2021</Year><Month>May</Month><Day>18</Day></PubDate>
          </JournalIssue>
        </Journal>
        <ArticleTitle>Insulin Resistance and <i>Diabetes</i> Mellitus.</ArticleTitle>
        <ELocationID EIdType="pii">1236</ELocationID>
        <ELocationID EIdType="doi">10.3390/cells10051236</ELocationID>
        <Abstract><AbstractText>Type 2 diabetes mellitus is progressive.</AbstractText></Abstract>
        <AuthorList>
          <Author><LastName>Burillo</LastName><ForeName>Jes&#250;s</ForeName><Initials>J</Initials></Author>
          <Author><LastName>Marqu&#233;s</LastName><ForeName>Patricia</ForeName></Author>
        </AuthorList>
        <Language>eng</Language>
      </Article>
    </MedlineCitation>
    <PubmedData>
      <ArticleIdList>
        <ArticleId IdType="pubmed">34069890</ArticleId>
        <ArticleId IdType="doi">10.3390/cells10051236</ArticleId>
      </ArticleIdList>
      <ReferenceList>
        <Reference><ArticleIdList>
          <ArticleId IdType="pubmed">32398822</ArticleId>
          <ArticleId IdType="doi">10.1038/not-ours</ArticleId>
        </ArticleIdList></Reference>
      </ReferenceList>
    </PubmedData>
  </PubmedArticle>
  <PubmedArticle>
    <MedlineCitation>
      <PMID>36693451</PMID>
      <Article>
        <Journal>
          <Title>Ageing research reviews</Title>
          <ISOAbbreviation>Ageing Res Rev</ISOAbbreviation>
          <JournalIssue><PubDate><Year>2023</Year><Month>03</Month></PubDate></JournalIssue>
        </Journal>
        <ArticleTitle>Defective proteostasis.</ArticleTitle>
        <Pagination><MedlinePgn>101862</MedlinePgn></Pagination>
        <ELocationID EIdType="doi">10.1016/j.arr.2023.101862</ELocationID>
        <ELocationID EIdType="pii">S1568-1637(23)00021-1</ELocationID>
        <AuthorList>
          <Author><LastName>Cozachenco</LastName><ForeName>Danielle</ForeName></Author>
        </AuthorList>
      </Article>
    </MedlineCitation>
    <PubmedData><ArticleIdList>
      <ArticleId IdType="pubmed">36693451</ArticleId>
      <ArticleId IdType="doi">10.1016/j.arr.2023.101862</ArticleId>
    </ArticleIdList></PubmedData>
  </PubmedArticle>
  <PubmedArticle>
    <MedlineCitation>
      <PMID>99999999</PMID>
      <Article>
        <Journal><Title>A Journal</Title>
          <JournalIssue><PubDate><MedlineDate>2021 May-Jun</MedlineDate></PubDate></JournalIssue>
        </Journal>
        <ArticleTitle>A consortium paper.</ArticleTitle>
        <ELocationID EIdType="pii">S0000-0000(21)00001-2</ELocationID>
        <Abstract>
          <AbstractText Label="BACKGROUND">Things were unclear.</AbstractText>
          <AbstractText Label="RESULTS">They became clear.</AbstractText>
        </Abstract>
        <AuthorList>
          <Author><CollectiveName>The Big Consortium</CollectiveName></Author>
        </AuthorList>
      </Article>
    </MedlineCitation>
    <PubmedData><ArticleIdList>
      <ArticleId IdType="pubmed">99999999</ArticleId>
    </ArticleIdList></PubmedData>
  </PubmedArticle>
</PubmedArticleSet>"""


def _efetch_transport(xml: str = _EFETCH_XML, seen: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(dict(request.url.params))
        return httpx.Response(200, content=xml.encode("utf-8"),
                              headers={"Content-Type": "text/xml"})

    return httpx.MockTransport(handler)


#: 一条真实形状的 `<PubmedBookArticle>`（照 PMID 30725641 的 efetch 响应裁的）。
#: 书的树和期刊论文**完全不一样**：`BookDocument/Book/...`，没有 MedlineCitation、
#: 没有 Journal。`<ReferenceList>` 是刻意留的——里面那个 `10.1038/not-ours` 和
#: `11112222` 是参考文献自己的标识符，用 `.//` 取就会被当成这一条的（§65.5）。
_EFETCH_BOOK_XML = """<?xml version="1.0"?>
<PubmedArticleSet>
  <PubmedBookArticle>
    <BookDocument>
      <PMID>30725641</PMID>
      <ArticleIdList>
        <ArticleId IdType="bookaccession">NBK536956</ArticleId>
      </ArticleIdList>
      <Book>
        <Publisher>
          <PublisherName>StatPearls Publishing</PublisherName>
          <PublisherLocation>Treasure Island (FL)</PublisherLocation>
        </Publisher>
        <BookTitle book="statpearls">StatPearls</BookTitle>
        <PubDate><Year>2023</Year><Month>01</Month></PubDate>
      </Book>
      <ArticleTitle book="statpearls" part="article-20538">Lewy <i>Bodies</i></ArticleTitle>
      <Language>eng</Language>
      <AuthorList Type="authors">
        <Author><LastName>Rocha Cabrero</LastName><ForeName>Franklyn</ForeName></Author>
        <Author><LastName>Morrison</LastName><ForeName>Elizabeth H.</ForeName></Author>
      </AuthorList>
      <Abstract>
        <AbstractText>Lewy bodies are protein inclusions.</AbstractText>
      </Abstract>
      <ReferenceList>
        <Reference>
          <ArticleIdList>
            <ArticleId IdType="doi">10.1038/not-ours</ArticleId>
            <ArticleId IdType="pubmed">11112222</ArticleId>
          </ArticleIdList>
        </Reference>
      </ReferenceList>
    </BookDocument>
    <PubmedBookData><History /></PubmedBookData>
  </PubmedBookArticle>
</PubmedArticleSet>"""


def test_lookup_by_pmids_does_not_silently_skip_a_book_chapter():
    """★★ 2026-10-28 真丢过一条：灌用户那 834 个 PMID 时 30725641（StatPearls
    「Lewy Bodies」）**静悄悄没进来**，因为 `lookup_by_pmids` 只遍历
    `./PubmedArticle`。调用方看到的是「这个 PMID 查不到」——和真的查不到长得
    一模一样，所以这种丢失不会有人发现。
    """
    out = lookup_by_pmids(["30725641"], transport=_efetch_transport(_EFETCH_BOOK_XML),
                          resolve=_FAKE_RESOLVE)

    assert set(out) == {"30725641"}, out
    record = out["30725641"]
    assert record.item_type == "book_chapter"
    #: 章名是标题、书名是容器（记成 book 的话章名会被当成书名）。
    assert record.title == "Lewy Bodies", record.title   # 行内 <i> 要拼回来
    assert record.container_title == "StatPearls"
    assert record.publisher == "StatPearls Publishing"
    assert record.year == 2023
    assert [a.family for a in record.authors] == ["Rocha Cabrero", "Morrison"]
    assert record.abstract == "Lewy bodies are protein inclusions."


def test_a_book_chapter_does_not_pick_up_its_references_identifiers():
    """★ 和期刊论文那条同一个形状：`<ReferenceList>` 里是别人的 ArticleId。
    书这条路更容易栽——它的 `ArticleIdList` 就在 `BookDocument` 底下，和参考
    文献那些只差一层。"""
    out = lookup_by_pmids(["30725641"], transport=_efetch_transport(_EFETCH_BOOK_XML),
                          resolve=_FAKE_RESOLVE)
    record = out["30725641"]
    assert record.doi is None, record.doi
    assert record.pmid == "30725641"


def test_one_batch_can_mix_journal_articles_and_book_chapters():
    """★ 两种节点在**同一个响应**里（真实情况就是这样：一批 200 个 PMID 里混着
    书章节）。只验单独一种的话，「改成只遍历 PubmedBookArticle」这种退化也能过。
    """
    mixed = _EFETCH_XML.replace(
        "</PubmedArticleSet>",
        _EFETCH_BOOK_XML.split("<PubmedArticleSet>")[1],
    )
    out = lookup_by_pmids(["34069890", "30725641"],
                          transport=_efetch_transport(mixed), resolve=_FAKE_RESOLVE)

    assert {"34069890", "30725641"} <= set(out), sorted(out)
    assert out["34069890"].item_type == "journal_article"
    assert out["30725641"].item_type == "book_chapter"


def test_lookup_by_pmids_keys_by_pmid():
    out = lookup_by_pmids(["34069890", "36693451", "99999999"],
                          transport=_efetch_transport(), resolve=_FAKE_RESOLVE)
    assert set(out) == {"34069890", "36693451", "99999999"}
    assert out["34069890"].title == "Insulin Resistance and Diabetes Mellitus."


def test_lookup_by_pmids_ignores_identifiers_from_the_reference_list():
    """★ 这条最承重。`<ReferenceList>` 里带着参考文献自己的 ArticleId；用
    `.//ArticleId` 取 DOI 会捞到 `10.1038/not-ours`——第一版 dump 就是这么
    打出几十个无关 DOI 的。所有路径必须锚定（`./`）。
    """
    out = lookup_by_pmids(["34069890"], transport=_efetch_transport(), resolve=_FAKE_RESOLVE)
    assert out["34069890"].doi == "10.3390/cells10051236"
    assert "not-ours" not in (out["34069890"].doi or "")
    assert "32398822" not in out, "参考文献里的 PMID 不是这一批的结果"


def test_lookup_by_pmids_reads_elocationid_by_type_not_position():
    """两条记录的 ELocationID 顺序相反（实测确有），所以按 EIdType 取。"""
    out = lookup_by_pmids(["34069890", "36693451"],
                          transport=_efetch_transport(), resolve=_FAKE_RESOLVE)
    assert out["34069890"].doi == "10.3390/cells10051236"
    assert out["36693451"].doi == "10.1016/j.arr.2023.101862"


#: `ArticleIdList` 里**没有** doi、只有 `ELocationID` 带着它的那种记录。
#: PubMed 的 ArticleIdList 是它自己的 id 列表，而 ELocationID 是文献本身
#: 声明的位置标识——处理流程没走完的新记录可能只有后者。兜底读 ELocationID
#: 就是为了这种形状；不读的话这条记录的 DOI 静悄悄丢掉。
_EFETCH_DOI_ONLY_IN_ELOCATION = """<?xml version="1.0"?>
<PubmedArticleSet><PubmedArticle>
  <MedlineCitation><PMID>44444444</PMID><Article>
    <Journal><Title>Ahead of Print Journal</Title>
      <JournalIssue><PubDate><Year>2026</Year></PubDate></JournalIssue></Journal>
    <ArticleTitle>Not fully processed yet.</ArticleTitle>
    <ELocationID EIdType="pii">S9999-9999(26)00001-1</ELocationID>
    <ELocationID EIdType="doi">10.9999/ahead.2026.1</ELocationID>
  </Article></MedlineCitation>
  <PubmedData><ArticleIdList>
    <ArticleId IdType="pubmed">44444444</ArticleId>
  </ArticleIdList></PubmedData>
</PubmedArticle></PubmedArticleSet>"""


def test_lookup_by_pmids_falls_back_to_the_elocationid_doi():
    """`ArticleIdList` 没有 doi 时读 `ELocationID` 里那个——**而且要按
    EIdType 取**：这条记录的第一个 ELocationID 是 pii，按位置取会把
    `S9999-9999(26)00001-1` 当成 DOI 写进去。
    """
    out = lookup_by_pmids(
        ["44444444"],
        transport=_efetch_transport(_EFETCH_DOI_ONLY_IN_ELOCATION),
        resolve=_FAKE_RESOLVE,
    )
    assert out["44444444"].doi == "10.9999/ahead.2026.1"


def test_lookup_by_pmids_uses_a_numeric_pii_as_pages_but_not_a_coded_one():
    """没有 MedlinePgn 时，纯数字的 pii 是文章号（Cells 那条是 1236）；
    `S0000-0000(21)00001-2` 这种 pii 不是页码，写进 pages 会出现在每一条
    引用的末尾。"""
    out = lookup_by_pmids(["34069890", "36693451", "99999999"],
                          transport=_efetch_transport(), resolve=_FAKE_RESOLVE)
    assert out["34069890"].pages == "1236"
    assert out["36693451"].pages == "101862"
    assert out["99999999"].pages is None


def test_lookup_by_pmids_gets_full_given_names():
    """efetch 把姓名拆开，所以拿得到全名——esummary 只给 'Burillo J'。"""
    out = lookup_by_pmids(["34069890"], transport=_efetch_transport(), resolve=_FAKE_RESOLVE)
    first = out["34069890"].authors[0]
    assert (first.family, first.given) == ("Burillo", "Jesús")


def test_lookup_by_pmids_keeps_a_collective_author_whole():
    out = lookup_by_pmids(["99999999"], transport=_efetch_transport(), resolve=_FAKE_RESOLVE)
    assert out["99999999"].authors[0].literal == "The Big Consortium"


def test_lookup_by_pmids_brings_back_abstracts():
    """★ esummary 响应里根本没有 abstract 字段，所以这个项目此前从 PubMed
    导进来的记录一条摘要都没有。换 efetch 的全部理由之一。"""
    out = lookup_by_pmids(["34069890"], transport=_efetch_transport(), resolve=_FAKE_RESOLVE)
    assert out["34069890"].abstract == "Type 2 diabetes mellitus is progressive."


def test_lookup_by_pmids_labels_structured_abstract_sections():
    out = lookup_by_pmids(["99999999"], transport=_efetch_transport(), resolve=_FAKE_RESOLVE)
    abstract = out["99999999"].abstract
    assert "BACKGROUND: Things were unclear." in abstract
    assert "RESULTS: They became clear." in abstract


def test_lookup_by_pmids_reads_both_month_spellings_and_medline_date():
    out = lookup_by_pmids(["34069890", "36693451", "99999999"],
                          transport=_efetch_transport(), resolve=_FAKE_RESOLVE)
    assert (out["34069890"].year, out["34069890"].month, out["34069890"].day) == (2021, 5, 18)
    assert (out["36693451"].year, out["36693451"].month) == (2023, 3)
    assert out["99999999"].year == 2021, "只有 MedlineDate 的那种也要出年份"


def test_lookup_by_pmids_batches_at_the_documented_size():
    """849 个 PMID 逐个查要 ≈5 分钟，批量是 5 次请求——分批这件事承重。"""
    seen: list = []
    pmids = [str(10000000 + i) for i in range(EFETCH_BATCH_SIZE + 3)]
    lookup_by_pmids(pmids, transport=_efetch_transport(seen=seen), resolve=_FAKE_RESOLVE)
    assert len(seen) == 2, f"{len(pmids)} 个 id 应该分 2 批，实际发了 {len(seen)} 次"
    assert len(seen[0]["id"].split(",")) == EFETCH_BATCH_SIZE
    assert len(seen[1]["id"].split(",")) == 3


def test_lookup_by_pmids_asks_for_xml_because_efetch_has_no_json():
    """实测：`retmode=json` 不报错，回的是一行纯 PMID 文本——比报错更坏。"""
    seen: list = []
    lookup_by_pmids(["34069890"], transport=_efetch_transport(seen=seen), resolve=_FAKE_RESOLVE)
    assert seen[0]["retmode"] == "xml"


def test_lookup_by_pmids_skips_a_pmid_that_came_back_with_nothing():
    """查不到的 PMID 用"键不存在"表达，不是塞一个空 Record。"""
    out = lookup_by_pmids(["34069890", "11111111"],
                          transport=_efetch_transport(), resolve=_FAKE_RESOLVE)
    assert "11111111" not in out


def test_lookup_by_pmids_raises_on_unparseable_xml():
    with pytest.raises(PubMedError):
        lookup_by_pmids(["34069890"], transport=_efetch_transport("<not xml"),
                        resolve=_FAKE_RESOLVE)


def test_lookup_by_pmids_sends_nothing_for_an_empty_list():
    seen: list = []
    assert lookup_by_pmids([], transport=_efetch_transport(seen=seen), resolve=_FAKE_RESOLVE) == {}
    assert seen == []
