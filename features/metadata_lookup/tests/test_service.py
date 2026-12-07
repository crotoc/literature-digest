from urllib.parse import quote

import httpx
import pytest

from adapters.sources.tests.pubmed_xml import efetch_xml
from caps.secrets import derive_key
from domain.connections import create_connection
from domain.jobs import claim_next_job, list_jobs
from domain.libraries import create_library
from domain.works import (
    add_identifier,
    create_work,
    get_work,
    list_provenance,
    purge_work,
)
from features.metadata_lookup import (
    JOB_KIND_BULK_REFRESH_METADATA,
    MetadataLookupFailed,
    enqueue_bulk_refresh_metadata,
    fetch_records_by_pmids,
    find_pmid_by_doi,
    find_record_by_title,
    lookup_record,
    lookup_records,
    refresh_work_metadata,
    run_bulk_refresh_job,
)
from infra.config import settings

ACCOUNT = 1

# 和 `features/metadata_lookup/service.py` 里 `_connections_secret_key()` 用
# 的是同一个推导方式——这是本模块定下的约定：任何要造一个"这个 feature 能解密"
# 的 connection 的测试，都必须用这把派生出来的密钥去加密，不能随手
# `caps.secrets.generate_key()` 另造一把（那是 `domain/connections` 自己
# 单测的做法，它不关心密钥从哪来；这里关心，因为这正是在测"密钥从哪来"这条
# 约定本身）。
CONNECTIONS_KEY = derive_key(
    settings().app_secret_key, salt=settings().app_secret_salt, purpose="connections"
)

CROSSREF_MESSAGE = {
    "DOI": "10.1038/s41586-019-1234-5",
    "type": "journal-article",
    "title": ["A Great Paper"],
    "author": [{"family": "Vaswani", "given": "Ashish"}],
    "container-title": ["Nature"],
    "volume": "573",
    "issue": "7774",
    "pages": "100-110",
    "publisher": "Nature Publishing Group",
    "published-print": {"date-parts": [[2019, 9, 12]]},
    "abstract": "<jats:p>We propose a new architecture.</jats:p>",
}


def _crossref_payload(doi: str | None = None) -> dict:
    message = dict(CROSSREF_MESSAGE)
    if doi is not None:
        message["DOI"] = doi
    return {"status": "ok", "message": message}


def _crossref_transport(status_code: int = 200, doi: str | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if status_code != 200:
            return httpx.Response(status_code, content=b"error")
        return httpx.Response(200, json=_crossref_payload(doi))

    return httpx.MockTransport(handler)


PMID = "31234567"
PUBMED_SUMMARY = {
    "uid": PMID,
    "title": "A randomized trial of something important.",
    "authors": [{"name": "Smith JA"}],
    "pubdate": "2019 Sep 12",
    "fulljournalname": "The New England Journal of Medicine",
    "source": "N Engl J Med",
    "volume": "381",
    "issue": "11",
    "pages": "1000-1010",
}


def _pubmed_transport(status_code: int = 200, found: bool = True):
    def handler(request: httpx.Request) -> httpx.Response:
        if status_code != 200:
            return httpx.Response(status_code, content=b"error")
        return httpx.Response(200, text=efetch_xml({PMID: PUBMED_SUMMARY} if found else {}))

    return httpx.MockTransport(handler)


_FAKE_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731


# ── lookup_record：crossref ────────────────────────────────────────────────


def test_lookup_record_crossref_success(db):
    record = lookup_record(
        db,
        account_id=ACCOUNT,
        source="crossref",
        identifier="10.1038/s41586-019-1234-5",
        transport=_crossref_transport(),
        resolve=_FAKE_RESOLVE,
    )
    assert record is not None
    assert record.title == "A Great Paper"
    assert record.doi == "10.1038/s41586-019-1234-5"


def test_lookup_record_crossref_uses_mailto_from_connection(db):
    create_connection(
        db,
        account_id=ACCOUNT,
        kind="source_credential",
        name="Crossref",
        config={"source": "crossref", "mailto": "researcher@example.org"},
    )
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(200, json=_crossref_payload())

    lookup_record(
        db,
        account_id=ACCOUNT,
        source="crossref",
        identifier="10.1038/s41586-019-1234-5",
        transport=httpx.MockTransport(handler),
        resolve=_FAKE_RESOLVE,
    )
    assert seen.get("mailto") == "researcher@example.org"


def test_lookup_record_prefers_default_connection(db):
    create_connection(
        db, account_id=ACCOUNT, kind="source_credential", name="Crossref A",
        config={"source": "crossref", "mailto": "a@example.org"},
    )
    create_connection(
        db, account_id=ACCOUNT, kind="source_credential", name="Crossref B",
        config={"source": "crossref", "mailto": "b@example.org"}, is_default=True,
    )
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(200, json=_crossref_payload())

    lookup_record(
        db,
        account_id=ACCOUNT,
        source="crossref",
        identifier="10.1038/x",
        transport=httpx.MockTransport(handler),
        resolve=_FAKE_RESOLVE,
    )
    assert seen.get("mailto") == "b@example.org"


def test_lookup_record_not_found_returns_none(db):
    record = lookup_record(
        db,
        account_id=ACCOUNT,
        source="crossref",
        identifier="10.9999/missing",
        transport=_crossref_transport(status_code=404),
        resolve=_FAKE_RESOLVE,
    )
    assert record is None


def test_lookup_record_wraps_adapter_error(db):
    with pytest.raises(MetadataLookupFailed):
        lookup_record(
            db,
            account_id=ACCOUNT,
            source="crossref",
            identifier="10.1038/whatever",
            transport=_crossref_transport(status_code=500),
            resolve=_FAKE_RESOLVE,
        )


def test_lookup_record_unknown_source_raises(db):
    with pytest.raises(ValueError):
        lookup_record(db, account_id=ACCOUNT, source="not-a-source", identifier="x")


# ── lookup_record：pubmed（api_key 来自加密的 connection）───────────────────


def test_lookup_record_pubmed_success_without_connection(db):
    record = lookup_record(
        db,
        account_id=ACCOUNT,
        source="pubmed",
        identifier=PMID,
        transport=_pubmed_transport(),
        resolve=_FAKE_RESOLVE,
    )
    assert record is not None
    assert record.pmid == PMID
    assert record.container_title == "The New England Journal of Medicine"


def test_lookup_record_pubmed_uses_decrypted_api_key(db):
    create_connection(
        db,
        account_id=ACCOUNT,
        kind="source_credential",
        name="PubMed",
        config={"source": "pubmed"},
        secret_plain="ncbi-real-api-key",
        secret_key=CONNECTIONS_KEY,
    )
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(200, text=efetch_xml({PMID: PUBMED_SUMMARY}))

    lookup_record(
        db,
        account_id=ACCOUNT,
        source="pubmed",
        identifier=PMID,
        transport=httpx.MockTransport(handler),
        resolve=_FAKE_RESOLVE,
    )
    assert seen.get("api_key") == "ncbi-real-api-key"


def test_lookup_record_pubmed_not_found_returns_none(db):
    record = lookup_record(
        db,
        account_id=ACCOUNT,
        source="pubmed",
        identifier="99999999",
        transport=_pubmed_transport(found=False),
        resolve=_FAKE_RESOLVE,
    )
    assert record is None


# ── lookup_records：批量，失败隔离 ──────────────────────────────────────────


def test_lookup_records_isolates_per_item_failures(db):
    good_doi = "10.1038/good"
    bad_doi = "10.1038/bad"
    good_path = quote(good_doi, safe="").encode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        if good_path in bytes(request.url.raw_path):
            return httpx.Response(200, json=_crossref_payload(good_doi))
        return httpx.Response(500, content=b"boom")

    outcomes = lookup_records(
        db,
        account_id=ACCOUNT,
        source="crossref",
        identifiers=[good_doi, bad_doi],
        transport=httpx.MockTransport(handler),
        resolve=_FAKE_RESOLVE,
    )
    assert outcomes[good_doi].error is None
    assert outcomes[good_doi].record.doi == good_doi
    assert outcomes[bad_doi].record is None
    assert outcomes[bad_doi].error is not None


# ── refresh_work_metadata ───────────────────────────────────────────────────


def test_refresh_work_metadata_fills_missing_fields_and_records_provenance(db, library_id):
    work = create_work(db, library_id=library_id, title=None)

    updated = refresh_work_metadata(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work.id,
        source="crossref",
        identifier="10.1038/s41586-019-1234-5",
        transport=_crossref_transport(),
        resolve=_FAKE_RESOLVE,
    )

    assert updated.title == "A Great Paper"
    assert updated.container_title == "Nature"

    provenance = list_provenance(db, work.id)
    assert len(provenance) == 1
    assert provenance[0].source == "crossref"
    assert provenance[0].source_id == "10.1038/s41586-019-1234-5"
    assert provenance[0].payload["title"] == "A Great Paper"


def test_refresh_work_metadata_does_not_overwrite_existing_fields(db, library_id):
    work = create_work(db, library_id=library_id, title="我自己的标题")

    updated = refresh_work_metadata(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work.id,
        source="crossref",
        identifier="10.1038/s41586-019-1234-5",
        transport=_crossref_transport(),
        resolve=_FAKE_RESOLVE,
    )
    assert updated.title == "我自己的标题"
    assert updated.container_title == "Nature"


def test_refresh_work_metadata_falls_back_to_existing_identifier(db, library_id):
    work = create_work(db, library_id=library_id)
    add_identifier(
        db, library_id=library_id, work_id=work.id, scheme="doi", value="10.1038/s41586-019-1234-5"
    )

    updated = refresh_work_metadata(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work.id,
        source="crossref",
        transport=_crossref_transport(),
        resolve=_FAKE_RESOLVE,
    )
    assert updated.title == "A Great Paper"


def test_refresh_work_metadata_raises_without_identifier(db, library_id):
    work = create_work(db, library_id=library_id)
    with pytest.raises(ValueError):
        refresh_work_metadata(
            db, account_id=ACCOUNT, library_id=library_id, work_id=work.id, source="crossref"
        )


def test_refresh_work_metadata_rejects_cross_library_work(db, library_id):
    other_library_id = create_library(db, owner_account_id=ACCOUNT, name="另一个库").id
    work = create_work(db, library_id=other_library_id)
    with pytest.raises(ValueError):
        refresh_work_metadata(
            db,
            account_id=ACCOUNT,
            library_id=library_id,
            work_id=work.id,
            source="crossref",
            identifier="10.1038/x",
        )


def test_refresh_work_metadata_not_found_leaves_work_unchanged(db, library_id):
    work = create_work(db, library_id=library_id, title=None)

    updated = refresh_work_metadata(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work.id,
        source="crossref",
        identifier="10.9999/missing",
        transport=_crossref_transport(status_code=404),
        resolve=_FAKE_RESOLVE,
    )
    assert updated.title is None
    assert list_provenance(db, work.id) == []


# ── find_record_by_title / fetch_records_by_pmids ────────────────────────

_EFETCH_ONE = """<?xml version="1.0"?>
<PubmedArticleSet><PubmedArticle>
  <MedlineCitation><PMID>36693451</PMID><Article>
    <Journal><Title>Ageing research reviews</Title>
      <JournalIssue><PubDate><Year>2023</Year></PubDate></JournalIssue></Journal>
    <ArticleTitle>Defective proteostasis in Alzheimer's disease.</ArticleTitle>
    <Abstract><AbstractText>Proteostasis matters.</AbstractText></Abstract>
    <AuthorList><Author><LastName>Cozachenco</LastName><ForeName>Danielle</ForeName></Author></AuthorList>
  </Article></MedlineCitation>
  <PubmedData><ArticleIdList><ArticleId IdType="pubmed">36693451</ArticleId></ArticleIdList></PubmedData>
</PubmedArticle></PubmedArticleSet>"""

_ESUMMARY_ONE = {
    "result": {
        "uids": ["36693451"],
        "36693451": {
            "uid": "36693451",
            "title": "Defective proteostasis in Alzheimer's disease.",
            "authors": [{"name": "Cozachenco D"}],
            "pubdate": "2023 Mar",
            "fulljournalname": "Ageing research reviews",
        },
    }
}


def _pubmed_search_transport(*, count, idlist, seen=None):
    """esearch 回命中数+id，efetch 回那一条。`find_record_by_title` 的第二步
    走的是 `lookup_record`（efetch），所以两个端点都要桩。"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if seen is not None:
            seen.append(dict(request.url.params))
        if "esearch.fcgi" in url:
            return httpx.Response(200, json={"esearchresult": {"count": str(count), "idlist": idlist}})
        result = _ESUMMARY_ONE["result"]
        return httpx.Response(200, text=efetch_xml({k: v for k, v in result.items() if k != "uids"}))

    return httpx.MockTransport(handler)


def test_find_record_by_title_uses_the_title_field_and_asks_for_relevance(db):
    """★ 两件都承重：检索式必须带 `[Title]`（否则是在全库自由词搜索），
    `sort=relevance` 必须发出去（E-utilities 不传时按**最新**排，不是相关度）。
    """
    seen: list = []
    match = find_record_by_title(
        db, account_id=ACCOUNT, title="Defective proteostasis in Alzheimer's disease",
        transport=_pubmed_search_transport(count=1, idlist=["36693451"], seen=seen),
        resolve=_FAKE_RESOLVE,
    )
    esearch_params = seen[0]
    assert esearch_params["term"].endswith("[Title]"), esearch_params["term"]
    assert esearch_params["sort"] == "relevance"
    assert match.hit_count == 1
    assert match.identifier == "36693451"
    assert match.record is not None


def test_find_record_by_title_reports_zero_hits_without_a_record(db):
    """`[Title]` 回 0 条时报出来，不退回自由词搜索——那会把"找不到"变成
    "给你一篇别的"。"""
    match = find_record_by_title(
        db, account_id=ACCOUNT, title="No Such Paper Anywhere At All",
        transport=_pubmed_search_transport(count=0, idlist=[]),
        resolve=_FAKE_RESOLVE,
    )
    assert match.hit_count == 0
    assert match.record is None
    assert match.identifier is None


def test_find_record_by_title_keeps_the_hit_count_when_there_are_many(db):
    """命中 1 条是查找，命中两万条是猜。两者都产出一条 record，所以这个数
    必须跟着回去。"""
    match = find_record_by_title(
        db, account_id=ACCOUNT, title="Amyloid beta and tau",
        transport=_pubmed_search_transport(count=20567, idlist=["36693451"]),
        resolve=_FAKE_RESOLVE,
    )
    assert match.hit_count == 20567
    assert match.record is not None


def test_find_record_by_title_refuses_an_empty_title(db):
    match = find_record_by_title(db, account_id=ACCOUNT, title="   ")
    assert match.record is None
    assert match.error


def test_fetch_records_by_pmids_returns_a_dict_keyed_by_pmid(db):
    def handler(request: httpx.Request) -> httpx.Response:
        assert "efetch.fcgi" in str(request.url), "批量口必须走 efetch，不是 esummary"
        return httpx.Response(200, content=_EFETCH_ONE.encode("utf-8"))

    out = fetch_records_by_pmids(
        db, account_id=ACCOUNT, pmids=["36693451", "11111111"],
        transport=httpx.MockTransport(handler), resolve=_FAKE_RESOLVE,
    )
    assert set(out) == {"36693451"}, "查不到的 PMID 用键不存在表达"
    assert out["36693451"].abstract == "Proteostasis matters."


def test_fetch_records_by_pmids_wraps_a_transport_failure(db):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    with pytest.raises(MetadataLookupFailed):
        fetch_records_by_pmids(
            db, account_id=ACCOUNT, pmids=["36693451"],
            transport=httpx.MockTransport(handler), resolve=_FAKE_RESOLVE,
        )


# ── 批量补元数据：排队 + worker handler ────────────────────────────────────────
#
# 2026-10-29 之前这条路是 `bulk_refresh_metadata`，在请求里逐篇同步查完，而它
# 在这一层**一条测试都没有**——唯一钉它的是 `app/api/v1/tests/test_exe.py` 里那条
# 「注入的 transport 真的被用上了」。那条判据跟着实现一起搬到这里：端点现在只排队，
# 那段网络 I/O 发生在 worker 里，端点那一层**量不到**它了。
#
# `_claim` 用真的 `claim_next_job`（照 features/ai_enrichment 那份），所以验到的是
# 真实顺序：排队 → 抢（queued → running）→ handler 收尾。handler 自己**不**做
# queued → running 那一步，那是 claim 的事；它收到的 job 已经是 running 了。


def _claim(db):
    claimed = claim_next_job(
        db, kinds=[JOB_KIND_BULK_REFRESH_METADATA], worker_id="test-worker", lease_seconds=600
    )
    assert claimed is not None, "排了队却抢不到——是不是 kind 写错了"
    return claimed


def _work_with_doi(db, library_id, *, doi="10.1038/s41586-019-1234-5"):
    work = create_work(db, library_id=library_id, title=None)
    add_identifier(db, library_id=library_id, work_id=work.id, scheme="doi", value=doi)
    return work


def test_enqueue_bulk_refresh_leaves_it_queued_and_looks_nothing_up(db, library_id):
    """★ 承重的是**最后那句**：排队的时候一次查询都不该发生。

    只断言 `status == "queued"` 的话，"排了队顺手还是在请求里跑完了"也照样绿——
    而那正是这一轮要消掉的东西（整段 I/O 攥着 SQLite 的写锁，§12.2）。标题还是
    `None` 才是"它真的什么都没做"的证据。
    """
    work = _work_with_doi(db, library_id)

    job = enqueue_bulk_refresh_metadata(
        db, account_id=ACCOUNT, library_id=library_id, source="crossref", work_ids=[work.id]
    )

    assert job.status == "queued"
    # 分母在排队的那一刻就是已知的，所以 total 现在就写进 counts——等 worker 跑
    # 起来才写的话，队列里那段时间进度条没有分母。
    assert job.counts == {"total": 1, "done": 0, "failed": 0}
    assert job.payload == {"source": "crossref", "work_ids": [work.id]}
    assert get_work(db, work.id).title is None


def test_enqueue_bulk_refresh_rejects_an_unknown_source_without_leaving_a_job(db, library_id):
    """一次性校验留在请求里——而且**不许留下一条 job**。

    留下的话用户在任务列表里看到一条莫名其妙失败（或永远 queued）的任务，而病根
    是他漏选了来源，那是他点之前就能改掉的。
    """
    work = _work_with_doi(db, library_id)
    before = len(list_jobs(db, account_id=ACCOUNT))

    with pytest.raises(ValueError):
        enqueue_bulk_refresh_metadata(
            db, account_id=ACCOUNT, library_id=library_id, source="scopus", work_ids=[work.id]
        )

    assert len(list_jobs(db, account_id=ACCOUNT)) == before


def test_run_bulk_refresh_job_fills_fields_through_the_injected_transport(db, library_id):
    """★ 这条钉的是「**注入的** transport 真的被用上了」——原来住在
    `app/api/v1/tests/test_exe.py` 的那条判据，搬到了这里。

    `"A Great Paper"` 这个字符串只可能来自固件里那个假 transport。handler 要是把
    transport 丢了没往 `refresh_work_metadata` 传，那一篇就会去打真的 Crossref，
    于是标题不是这个（或者查不到、记成 failed）——两种结局都红。
    """
    work = _work_with_doi(db, library_id)
    enqueue_bulk_refresh_metadata(
        db, account_id=ACCOUNT, library_id=library_id, source="crossref", work_ids=[work.id]
    )

    result = run_bulk_refresh_job(
        db, _claim(db), transport=_crossref_transport(), resolve=_FAKE_RESOLVE
    )

    assert result.job.status == "succeeded"
    assert result.job.counts == {"total": 1, "done": 1, "failed": 0}
    assert get_work(db, work.id).title == "A Great Paper"


def test_run_bulk_refresh_job_isolates_one_failure_and_still_does_the_rest(db, library_id):
    """单篇失败隔离：没有对应 scheme 标识符的那一篇记一条 failed outcome，
    其余照查。父 job 收成 `failed`——"2 篇里 1 篇失败"这个结论只有 handler 算得
    出来，交给 worker 兜底的话它只知道"handler 没抛异常"。
    """
    good = _work_with_doi(db, library_id)
    bare = create_work(db, library_id=library_id, title=None)  # 一个标识符都没有
    enqueue_bulk_refresh_metadata(
        db, account_id=ACCOUNT, library_id=library_id, source="crossref",
        work_ids=[good.id, bare.id],
    )

    result = run_bulk_refresh_job(
        db, _claim(db), transport=_crossref_transport(), resolve=_FAKE_RESOLVE
    )

    assert result.job.status == "failed"
    assert result.job.counts == {"total": 2, "done": 1, "failed": 1}
    statuses = {outcome.work_id: outcome.status for outcome in result.outcomes}
    assert statuses == {good.id: "done", bare.id: "failed"}
    assert get_work(db, good.id).title == "A Great Paper"


def test_run_bulk_refresh_job_reads_the_source_from_the_payload(db, library_id):
    """★ `source` 必须从 payload 读，不能在 handler 里写死一个。

    判据造得能分辨：这一篇只有 **doi**，而 payload 里写的是 **pubmed**（要 pmid）。
    照 payload 走 → 这篇没有 pmid → failed；写死 crossref 的话，固件那个 transport
    会让它成功。所以"写死 crossref"和"照 payload 走"在这条断言上结局相反。
    """
    work = _work_with_doi(db, library_id)
    enqueue_bulk_refresh_metadata(
        db, account_id=ACCOUNT, library_id=library_id, source="pubmed", work_ids=[work.id]
    )

    result = run_bulk_refresh_job(
        db, _claim(db), transport=_crossref_transport(), resolve=_FAKE_RESOLVE
    )

    assert result.job.counts == {"total": 1, "done": 0, "failed": 1}
    assert get_work(db, work.id).title is None


def test_run_bulk_refresh_job_survives_a_work_deleted_after_it_was_queued(db, library_id):
    """★★ 排队化**新开**了一个时间窗：排队到真跑之间，文献可以被删掉。

    那时 `refresh_work_metadata` 第一行的 `get_work` 抛 `WorkNotFound`——它继承
    `NotFound`/`AppError`，**不是** `ValueError`。同步那版只接
    `(ValueError, MetadataLookupFailed)`，照搬过来的话这个异常会穿过逐篇隔离、
    把整条 job 炸掉：50 篇里第 3 篇被删了，后面 47 篇一篇都不跑。

    这条测试是 2026-10-29 实跑抓到那个缺陷之后补的（探针自己 purge 了那篇，而
    worker 还没轮到它，job 的 reason 就是一句「文献不存在：927」）。承重的是
    **后面那篇照样跑完**——只断言 job 收成 failed 的话，"整条炸掉"也是 failed。
    """
    gone = _work_with_doi(db, library_id, doi="10.1000/gone")
    survivor = _work_with_doi(db, library_id)
    enqueue_bulk_refresh_metadata(
        db, account_id=ACCOUNT, library_id=library_id, source="crossref",
        work_ids=[gone.id, survivor.id],
    )
    purge_work(db, gone.id)          # 排完队之后它没了
    db.commit()

    result = run_bulk_refresh_job(
        db, _claim(db), transport=_crossref_transport(), resolve=_FAKE_RESOLVE
    )

    assert result.job.status == "failed"
    assert result.job.counts == {"total": 2, "done": 1, "failed": 1}
    statuses = {outcome.work_id: outcome.status for outcome in result.outcomes}
    assert statuses == {gone.id: "failed", survivor.id: "done"}
    # ★ 这一句才是"没被整条炸掉"的证据
    assert get_work(db, survivor.id).title == "A Great Paper"


@pytest.mark.parametrize("count,idlist,expected", [(1, [PMID], PMID), (0, [], None), (2, [PMID, "2"], None)])
def test_find_pmid_by_doi_only_accepts_a_single_hit(db, count, idlist, expected):
    """认错一篇会把别人的摘要安到这篇上，所以只认唯一命中。"""
    seen: list = []
    got = find_pmid_by_doi(
        db, account_id=ACCOUNT, doi="10.1000/abc",
        transport=_pubmed_search_transport(count=count, idlist=idlist, seen=seen), resolve=_FAKE_RESOLVE,
    )
    assert got == expected and seen[0]["term"] == "10.1000/abc[AID]"


def test_refresh_from_pubmed_works_for_a_paper_that_only_has_a_doi(db):
    library = create_library(db, owner_account_id=ACCOUNT, name="doi-only")
    work = create_work(db, library_id=library.id, title="只有 DOI")
    add_identifier(db, library_id=library.id, work_id=work.id, scheme="doi", value="10.1000/abc")
    updated = refresh_work_metadata(
        db, account_id=ACCOUNT, library_id=library.id, work_id=work.id, source="pubmed",
        # esearch 回的 PMID 要和 efetch 回的那条对得上（_ESUMMARY_ONE 是 36693451）
        transport=_pubmed_search_transport(count=1, idlist=["36693451"]), resolve=_FAKE_RESOLVE,
    )
    assert updated.abstract
