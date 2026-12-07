"""features/fulltext 单测：真实跑完整条"在线查找 PDF"流水线。

这里**不用** mock 掉 service 自己的任何一步：resolver、fetcher、fileprobe、
blobstore、attachments 全都真跑，只把最外层的 HTTP 换成
`httpx.MockTransport`（和 `adapters/fetchers/tests/test_direct.py` 同一个
套路）。之前这个文件全是 "能不能 import" 的烟雾测试，结果
`service.py` 里把阶段名当 job status 传给 `transition` 这种"一调用就抛"
的 bug 一直没被发现。

注意：`caps/httpfetch` 的 SSRF 防护会对 host 做一次真实 DNS 解析
（`resolve` 钩子没有透到 `adapters/fetchers/direct` 和
`adapters/resolvers/generic_html` 的签名上），所以这些用例用的是
`example.com` 这个能解析到公网地址的域名——字节还是 MockTransport 给的，
不会真的发出请求。
"""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import MockTransport, Response

from domain.accounts import create_api_token
from domain.connections import record_check_result
from domain.jobs import (
    REASON_WAITED_TOO_LONG,
    REASON_WORKER_LOST,
    claim_next_job,
    get_job,
    list_child_jobs,
    list_jobs,
)
from domain.jobs.models import Job
from domain.jobs.service import STATUSES, TERMINAL_STATUSES
from features.fulltext import (
    EXTENSION_REASONS,
    FAILED_CARD_TTL_SECONDS,
    FULLTEXT_BATCH_SIZE,
    FULLTEXT_STAGE_LABELS,
    FULLTEXT_STAGES,
    FULLTEXT_TRANSITIONS,
    JOB_KIND_BULK_FULLTEXT,
    JOB_KIND_FULLTEXT,
    JOB_KIND_PROXY_TEST,
    MAX_RESUME_RECHECKS,
    REASON_ACCESS_RESTRICTED,
    REASON_AUTH_REQUIRED,
    REASON_AWAITING_RESUME,
    REASON_CAPTCHA_REQUIRED,
    REASON_CRA_UNSOLVABLE,
    REASON_FETCH_EXHAUSTED,
    REASON_FETCHING,
    REASON_NO_PROXY_CONFIGURED,
    REASON_PDF_FOUND,
    REASON_PDF_NOT_FOUND,
    REASON_PROXY_LOGIN,
    REASON_PROXY_LOGIN_AWAITING,
    REASON_PROXY_NOT_SIGNED_IN,
    REASON_PROXY_OK,
    REASON_PROXY_PROBE,
    REASON_PROXY_RETRY,
    REASON_PROXY_SETTLE,
    REASON_RECHECK,
    REASON_RESUME_REQUESTED,
    REASON_RESUME_TIMED_OUT,
    RETRYABLE_FAILURE_REASONS,
    TERMINAL_FAILURES,
    FulltextWorkState,
    active_proxy,
    add_proxy,
    cancel_fulltext_job,
    classify_observation,
    enqueue_bulk_fulltext,
    history_for_work,
    initiate_fulltext_download,
    latest_states_for_works,
    list_pending_for_extension,
    next_command_for_job,
    proxy_login_running,
    proxy_test_status,
    proxy_url,
    record_observation,
    record_upload,
    request_resume,
    run_bulk_fulltext_job,
    start_proxy_login,
    start_proxy_test,
)
from features.fulltext.service import (
    PATIENCE_FOR_EXTENSION_SECONDS,
    PATIENCE_FOR_PROXY_TEST_SECONDS,
    PROXY_PROBE_HOST_PATTERN,
    find_trace_for_job,
)

ACCOUNT = 1

ARTICLE_URL = "https://example.com/article/1"
PDF_URL = "https://example.com/paper.pdf"
# 挡路的那一页：Cloudflare 把文章页顶掉之后的那个地址，和文章页本身不是一个 URL。
CAPTCHA_URL = "https://example.com/cdn-cgi/challenge"
# 真实的 Vanderbilt 那条（从 Paperpile 设置页的 DOM 里读出来的）。
VU_PROXY = "http://proxy.library.vanderbilt.edu/login?url=$@"


def _install_extension(db) -> None:
    """让这个账号"装上扩展"——判据是有一个没吊销的 api_token（⑥.a 那个住处）。

    一处定义，理由同 `_set_proxy`。★ 为什么测试里要造这一行：⑥ 之后
    「撞墙交不交给扩展」由 `initiate_fulltext_download` 自己问
    `domain/accounts.has_browser_extension`，不再由调用方传一个 bool。
    所以"交给扩展"这条路**必须先真的装上扩展**才走得到——这正是想要的：
    以前传 `escalate_to_extension=True` 可以凭空断言一条现实里不成立的路。
    """
    create_api_token(db, ACCOUNT, name="测试扩展")


def _set_proxy(db, template: str = VU_PROXY) -> None:
    """给这个账号配一条机构代理（2026-10-23 起存在 `domain/connections` 上）。

    一处定义：原来这三行在这个文件里抄了 7 遍，而代理换存法的时候要改 7 处。
    """
    add_proxy(db, account_id=ACCOUNT, name="测试代理", template=template)

# 带 citation_pdf_url 的文章页——resolver 认的最高优先级那条。
ARTICLE_HTML = (
    '<html><head><meta name="citation_pdf_url" content="' + PDF_URL + '"></head>'
    "<body>正文</body></html>"
).encode()

# 一个 PDF 候选都推不出来的页面（没有 meta、没有像 PDF 的链接）。
BARE_HTML = b"<html><head><title>paywall</title></head><body>Sign in</body></html>"

PDF_BYTES = (
    b"%PDF-1.4\n"
    b"1 0 obj\n"
    b"<< /Type /Catalog /Pages 2 0 R >>\n"
    b"endobj\n"
    b"2 0 obj\n"
    b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>\n"
    b"endobj\n"
    b"3 0 obj\n"
    b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\n"
    b"endobj\n"
    b"xref\n"
    b"0 4\n"
    b"0000000000 65535 f \n"
    b"0000000009 00000 n \n"
    b"0000000058 00000 n \n"
    b"0000000115 00000 n \n"
    b"trailer\n"
    b"<< /Size 4 /Root 1 0 R >>\n"
    b"startxref\n"
    b"200\n"
    b"%%EOF\n"
)


def _transport(*, article=ARTICLE_HTML, pdf=PDF_BYTES, log=None):
    """同一个 transport 要同时伺候两种请求：resolver 抓文章页、fetcher 抓
    PDF（service 把同一个 transport 原样转给两个 adapter）。按 URL 后缀分。

    `pdf=None` 表示 PDF 链接返回的不是 PDF（付费墙 HTML），用来测"候选都
    取不到"那条路。
    """

    def handler(request):
        url = str(request.url)
        if log is not None:
            log.append(url)
        if url.endswith(".pdf"):
            if pdf is None:
                return Response(200, content=b"<html>paywall</html>")
            return Response(200, content=pdf, headers={"content-type": "application/pdf"})
        return Response(200, content=article, headers={"content-type": "text/html"})

    return MockTransport(handler)


def _trace_for(db, job_id):
    from domain.traces.models import Trace

    return db.query(Trace).filter_by(job_id=job_id).one()


# ── 阶段词汇和 domain/jobs 的状态词汇必须对得上 ───────────────────────────


def test_transitions_only_use_real_job_statuses():
    """回归：`FULLTEXT_TRANSITIONS` 里出现的每一个状态都必须是
    `domain/jobs` 认识的那几个之一。原来这张表里写的是
    queued/resolving/fetching/... 这种流水线阶段，`transition` 第一行就会
    `ValueError: 未知状态 'resolving'`——整条路从来没跑通过。
    """
    for current, targets in FULLTEXT_TRANSITIONS.items():
        assert current in STATUSES, current
        for target in targets:
            assert target in STATUSES, target


def test_stages_are_not_job_statuses():
    """阶段词汇是记在 `reason` / trace 里的，刻意**不**和 job status 重名
    （除了终态语义不同的那几个，这里断言阶段名不会被误当成 status 用）。
    """
    assert "resolving" in FULLTEXT_STAGES
    assert not set(FULLTEXT_STAGES) & STATUSES


def test_public_surface_is_exported():
    """三文件导出链：service 定义 → contract 再导出 → __init__ 再导出。
    漏掉 __init__.py 会在服务启动时报 ImportError，这个坑踩过。
    """
    assert callable(initiate_fulltext_download)
    assert callable(enqueue_bulk_fulltext)
    assert callable(run_bulk_fulltext_job)
    assert callable(record_observation)
    assert callable(record_upload)


# ── 单篇：失败的三条路 ───────────────────────────────────────────────────


def test_no_identifier_fails_before_any_http(db, library_id, work_without_identifiers, blob_store):
    """没有 DOI 也没有 PMID → 推导不出来源 URL，直接失败在 resolving，
    不发任何请求（transport 都没传）。
    """
    outcome = initiate_fulltext_download(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_without_identifiers,
        blob_store=blob_store,
    )

    assert outcome.status == "failed"
    assert outcome.stage == "resolving"
    assert "DOI/PMID" in outcome.reason
    assert outcome.attachment_id is None
    assert get_job(db, outcome.job_id).status == "failed"


def test_no_candidates_fails_at_resolving(db, library_id, work_with_doi, blob_store):
    """文章页上推不出任何 PDF 候选 → 失败在 resolving，trace 终态是 failed。"""
    outcome = initiate_fulltext_download(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_with_doi,
        blob_store=blob_store,
        source_url=ARTICLE_URL,
        transport=_transport(article=BARE_HTML),
    )

    assert outcome.status == "failed"
    assert outcome.stage == "resolving"
    assert get_job(db, outcome.job_id).status == "failed"
    assert _trace_for(db, outcome.job_id).final_status == "failed"


def test_all_candidates_fail_at_fetching(db, library_id, work_with_doi, blob_store):
    """候选推出来了，但下载回来的不是 PDF（付费墙）→ 失败在 fetching，
    理由里要带上每个候选的失败原因，不是一句干巴巴的"失败"。
    """
    outcome = initiate_fulltext_download(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_with_doi,
        blob_store=blob_store,
        source_url=ARTICLE_URL,
        transport=_transport(pdf=None),
    )

    assert outcome.status == "failed"
    assert outcome.stage == "fetching"
    assert "probe_failed" in outcome.reason
    assert get_job(db, outcome.job_id).status == "failed"


# ── 单篇：成功的那条路 ───────────────────────────────────────────────────


def test_success_stores_pdf_and_attaches_it(db, library_id, work_with_doi, blob_store):
    """成功路径必须一路跑到底：字节进 blobstore、挂成 role=main 的附件、
    job succeeded、trace succeeded。
    """
    from domain.attachments import list_attachments_for_work

    outcome = initiate_fulltext_download(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_with_doi,
        blob_store=blob_store,
        source_url=ARTICLE_URL,
        transport=_transport(),
    )

    assert outcome.status == "succeeded"
    assert outcome.stage == "stored"
    assert outcome.attachment_id is not None
    assert get_job(db, outcome.job_id).status == "succeeded"
    assert _trace_for(db, outcome.job_id).final_status == "succeeded"

    attachments = list_attachments_for_work(db, work_with_doi)
    assert len(attachments) == 1
    assert attachments[0].content_type == "application/pdf"
    assert attachments[0].role == "main"
    assert attachments[0].filename.endswith(".pdf")
    assert blob_store.exists(attachments[0].digest)


def test_candidate_pdf_url_is_the_one_fetched(db, library_id, work_with_doi, blob_store):
    """先抓文章页、再抓文章页里 citation_pdf_url 指的那个链接——顺序和目标
    都不能错（resolver → fetcher 这条接线以前根本不存在）。
    """
    log = []
    initiate_fulltext_download(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_with_doi,
        blob_store=blob_store,
        source_url=ARTICLE_URL,
        transport=_transport(log=log),
    )

    assert log[0] == ARTICLE_URL
    assert PDF_URL in log


# ── 来源 URL 的推导 ─────────────────────────────────────────────────────


def test_doi_derives_doi_org_source_url(db, library_id, work_with_doi, blob_store):
    """不传 source_url 时按 DOI 推导成 doi.org 直链（出版商会把它重定向到
    文章页，再交给 resolver）。断言的是 trace 上记下的来源，不依赖网络。
    """
    outcome = initiate_fulltext_download(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_with_doi,
        blob_store=blob_store,
        transport=_transport(article=BARE_HTML),
    )

    assert _trace_for(db, outcome.job_id).source_url == "https://doi.org/10.1/abc"


def test_pmid_derives_pubmed_source_url(db, library_id, work_with_pmid, blob_store):
    """没有 DOI 时退到 PMID 的 PubMed 文章页。"""
    outcome = initiate_fulltext_download(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_with_pmid,
        blob_store=blob_store,
        transport=_transport(article=BARE_HTML),
    )

    assert _trace_for(db, outcome.job_id).source_url == "https://pubmed.ncbi.nlm.nih.gov/12345/"


def test_child_job_links_to_parent(db, library_id, work_with_doi, blob_store):
    from domain.jobs import create_job

    parent = create_job(db, account_id=ACCOUNT, kind="fulltext_batch", library_id=library_id)
    outcome = initiate_fulltext_download(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_with_doi,
        blob_store=blob_store,
        source_url=ARTICLE_URL,
        transport=_transport(),
        parent_job_id=parent.id,
    )

    assert get_job(db, outcome.job_id).parent_job_id == parent.id


# ── 批量（2026-10-30 起只排队，由 app/worker 跑）─────────────────────────
#
# `_claim_bulk` 用的是真的 `claim_next_job`（照 features/ai_enrichment 和
# features/metadata_lookup 那两份），所以验到的是**真实顺序**：排队 → 抢
# （queued → running）→ handler 收尾。handler 自己**不**做 queued → running，
# 那是 claim 的事。"worker 真的登记了这个 kind"由 app/worker 自己的测试钉。


def _claim_bulk(db):
    claimed = claim_next_job(
        db, kinds=[JOB_KIND_BULK_FULLTEXT], worker_id="test-worker", lease_seconds=600
    )
    assert claimed is not None, "排了队却抢不到——是不是 kind 写错了"
    return claimed


def _enqueue_and_run(db, library_id, work_ids, blob_store, **kwargs):
    """排一条 + 照 worker 那样跑完，返回 handler 的结果。"""
    enqueue_bulk_fulltext(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=work_ids, **kwargs
    )
    return run_bulk_fulltext_job(
        db, _claim_bulk(db), blob_store=blob_store, transport=_transport()
    )


def test_enqueue_bulk_fulltext_leaves_it_queued_and_fetches_nothing(
    db, library_id, work_with_doi, blob_store
):
    """排队的时候一个 PDF 都不该下。

    ★ **这件事主要是「结构」保证的，不是这条断言保证的**：
    `enqueue_bulk_fulltext` **没有 `blob_store` 这个参数**，所以它根本没地方放
    字节——想在这里顺手取完全文，先得改签名。那条附件断言因此拦的是"将来有人
    给它加了 blob_store 又顺手跑起来"，而不是今天的某个分支。
    真正能被变异咬住的是 `status == "queued"`（排完队就把它推成 running 的话，
    worker 那边 `claim_next_job` 再也抢不到它）。
    """
    #: ★ 解包成一个本身就是断言：1 篇就该是 1 条 job（`FULLTEXT_BATCH_SIZE` 以内
    #: 的选中不该被切开）。切批逻辑自己由下面那条专门的测试钉。
    (job,) = enqueue_bulk_fulltext(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_with_doi],
    )

    assert job.status == "queued"
    assert job.counts == {"total": 1, "done": 0, "skipped": 0, "failed": 0, "awaiting": 0}
    #: ★ payload 里**只有** work_ids。2026-11-02 之前还冻着一个
    #: `escalate_to_extension`，那个决定已经被用户推翻（批量从不等人）。
    assert job.payload == {"work_ids": [work_with_doi]}
    from domain.attachments import list_attachments_for_work

    assert list_attachments_for_work(db, work_with_doi) == []


def test_a_big_selection_is_split_into_batches(db, library_id):
    """★★ 多选自动分批（2026-11-02，用户定）。

    钉三件事，每一件都对应一种真会发生的坏法：

    1. **批数和每批的篇数**。切错了的直接后果是一条 job 装了几百篇，然后在第 3600
       秒被 worker 自己的扫租约标成 `worker_lost`——跑到一半的那批显示成"失败"而
       不是"没跑完"，事后分不清哪些是真失败、哪些压根没轮到。
    2. **一篇不丢、一篇不重**（并集 == 输入，总长度 == 输入长度）。off-by-one 的切
       法（`range` 的步长写成 `SIZE-1`、切片写成 `[start:start+SIZE-1]`）会让中间那
       几篇悄悄掉地上，而批数看着是对的。
    3. **每批的 `counts.total` 是这一批的篇数**。抄成全局总数的话横幅上那句话会变成
       25 × 482（`activity.progress_text` 把同一个名字下的几条 job 加起来）。

    ★ **这里的 work_id 是假的整数，刻意的。** `enqueue_bulk_fulltext` 只把它们写进
      payload，不查文献存不存在（真跑是 `run_bulk_fulltext_job` 的事）。为了量"切得
      对不对"而去造 43 篇真文献，测的就不再只是切批，而且慢几十倍。
    """
    size = FULLTEXT_BATCH_SIZE
    work_ids = list(range(1000, 1000 + 2 * size + 3))

    jobs = enqueue_bulk_fulltext(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=work_ids,
    )

    assert [len(job.payload["work_ids"]) for job in jobs] == [size, size, 3]
    assert [job.counts["total"] for job in jobs] == [size, size, 3]
    chained = [wid for job in jobs for wid in job.payload["work_ids"]]
    assert chained == work_ids, "切批既不能丢也不能重，顺序也不该乱"
    assert all(job.status == "queued" for job in jobs)


def test_a_selection_that_exactly_fills_one_batch_is_not_split(db, library_id):
    """正好一批**不切成两条**（第二条会是空的）。

    `range(0, n, size)` 对 `n == size` 只给一个起点，所以今天是对的；这条钉的是
    "边界上别多出一条 total=0 的 job"——那条 job 会在横幅上显示成一个永远跑不完
    的分母，而且 worker 还得抢它一次。
    """
    jobs = enqueue_bulk_fulltext(
        db, account_id=ACCOUNT, library_id=library_id,
        work_ids=list(range(2000, 2000 + FULLTEXT_BATCH_SIZE)),
    )

    assert len(jobs) == 1
    assert jobs[0].counts["total"] == FULLTEXT_BATCH_SIZE


def test_selecting_nothing_queues_nothing(db, library_id):
    """选中 0 篇 → 0 条 job。

    「N 篇 → ceil(N/size) 条」这条算术对 0 的答案就是 0。2026-11-02 之前它会排一条
    `total=0`、立刻成功的 job，而那条 job 没有任何消费方——横幅上多一行"取全文
    0 / 0"，用户看不出发生了什么。两个调用方自己挡空选中（网页在表单那一层，
    `exe` 回 400）。
    """
    assert enqueue_bulk_fulltext(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[],
    ) == ()


def test_bulk_all_succeed(db, library_id, work_with_doi, work_with_pmid, blob_store):
    """两篇都能取到 → 父 job succeeded、counts 全对、每篇一个独立子 job
    （长流程批量的粒度规则：失败的那几篇要能单独看、单独重试）。
    """
    result = _enqueue_and_run(
        db, library_id, [work_with_doi, work_with_pmid], blob_store
    )

    assert result.job.status == "succeeded"
    assert result.job.counts == {"total": 2, "done": 2, "skipped": 0, "failed": 0, "awaiting": 0}
    assert [o.status for o in result.outcomes] == ["succeeded", "succeeded"]

    children = list_child_jobs(db, result.job.id)
    assert len(children) == 2
    assert {c.id for c in children} == {o.job_id for o in result.outcomes}


def test_bulk_partial_failure_does_not_abort_the_rest(
    db, library_id, work_without_identifiers, work_with_doi, blob_store
):
    """第一篇没标识符直接失败，**不能**中断后面那篇；父 job 记 failed
    （有失败项就不算全成），counts 分开计。
    """
    result = _enqueue_and_run(
        db, library_id, [work_without_identifiers, work_with_doi], blob_store
    )

    assert result.job.status == "failed"
    assert result.job.counts == {"total": 2, "done": 1, "skipped": 0, "failed": 1, "awaiting": 0}
    by_work = {o.work_id: o for o in result.outcomes}
    assert by_work[work_without_identifiers].status == "failed"
    assert by_work[work_with_doi].status == "succeeded"


def test_bulk_without_an_extension_fails_on_a_wall_and_ignores_a_legacy_escalate_payload(
    db, library_id, work_with_doi, work_with_pmid, blob_store
):
    """★ **没装扩展**的账号，批量撞墙 = 当场失败；老 payload 里的
    `escalate_to_extension` 照旧不算数。

    ⚠️ 这条的前提 2026-11-05（⑥）窄了一圈：以前是「批量从不交给扩展」，
    现在是「**没装扩展的账号**批量撞墙就失败」——装了的走另一条，见下一条测试。
    这个 fixture 里一个 api_token 都没造，所以走的是这一支。
    没装扩展还 park 的话，job 会停在等一个永远不会来的客户端。

    判据造得能分辨两件事：

    1. `BARE_HTML` 是个付费墙页（推不出 PDF 候选）→ 那一篇必须是 `failed`、
       父 job 也 `failed`。要是 handler 还会 escalate，它会是 `awaiting_extension`
       且父 job `succeeded`——两种结局相反，分辨得出来。
    2. **第二篇那条 job 的 payload 里手工塞了 `escalate_to_extension: True`**，模拟
       2026-11-02 之前排的队。handler 必须**无视**它：照它跑等于让一条老队列决定
       今天的行为。要是 handler 还在读 payload，这一篇就会停在 running。

    ★ 两篇用不同的文献：同一篇跑两次会撞上「同一篇只许有一条在跑的取件任务」那道
      闸、回 `skipped`，把想分辨的东西盖掉。
    """
    # ① 正常排的队：payload 里压根没有那个键
    (job,) = enqueue_bulk_fulltext(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_with_doi]
    )
    assert "escalate_to_extension" not in (job.payload or {}), job.payload
    assert set(job.counts) == {"total", "done", "skipped", "failed", "awaiting"}, job.counts

    result = run_bulk_fulltext_job(
        db, _claim_bulk(db), blob_store=blob_store, transport=_transport(article=BARE_HTML)
    )
    assert [o.status for o in result.outcomes] == ["failed"], result.outcomes
    assert result.job.status == "failed"
    assert result.job.counts["failed"] == 1
    assert result.job.counts["awaiting"] == 0, result.job.counts

    #: ★ **待处理栈不会因为批量多出条目**（完成标准 5）。栈的判据是
    #: `status == "blocked"`（见 `app/pages/activity/attention.py`），所以这里量的
    #: 就是那个判据能看到的东西：这条批量的每一个子 job 都已经是终态，没有一个
    #: 停在 `blocked`、也没有一个还在 `running` 等人。
    #: 判据放在这一层而不是去 `/activity` 上数条目：栈那边只会告诉我"现在是 0"，
    #: 而 0 也可能是因为我造的数据不对（§39.J17「判据要跟着它量得到的那一层走」）。
    children = list_child_jobs(db, result.job.id)
    assert children, "撞墙那一篇也该留下一条子 job"
    assert [c.status for c in children] == ["failed"], [(c.status, c.reason) for c in children]
    assert all(c.status in TERMINAL_STATUSES for c in children), children

    # ② 老队列：payload 里还留着 True，必须被无视
    (legacy,) = enqueue_bulk_fulltext(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_with_pmid]
    )
    row = db.get(Job, legacy.id)
    row.payload_json = {**row.payload_json, "escalate_to_extension": True}
    db.commit()

    result2 = run_bulk_fulltext_job(
        db, _claim_bulk(db), blob_store=blob_store, transport=_transport(article=BARE_HTML)
    )
    assert [o.status for o in result2.outcomes] == ["failed"], result2.outcomes
    assert result2.job.status == "failed"


# ── ①.c 批量闸：代理会话已知是死的，整批一篇都不取 ───────────────────────
#
# 三条一起看才是判据：拦住该拦的、**放过不该拦的**、以及后面那些批自动一起拦住。


def _run_bulk_logging(db, library_id, work_ids, blob_store):
    """排一批 + 照 worker 跑，顺手记下**真的发出去过哪些 HTTP**。

    「一篇都不取」这件事只有看联网记录才算量到了——只看 job 状态的话，一个
    「跑完了但每篇都失败」的批次和「一篇都没碰」长得一样。
    """
    log: list[str] = []
    enqueue_bulk_fulltext(db, account_id=ACCOUNT, library_id=library_id, work_ids=work_ids)
    result = run_bulk_fulltext_job(
        db, _claim_bulk(db), blob_store=blob_store, transport=_transport(log=log)
    )
    return result, log


def test_a_known_dead_proxy_session_stops_the_batch_before_the_first_fetch(
    db, library_id, work_with_doi, work_with_pmid, blob_store
):
    """★★ 上一轮 175 篇白跑，就是这道闸不存在。

    会话在实跑中途死掉（拐点 2026-11-02 23:23），之后又空转了一个半小时。
    「会话死了」当时只活在那些子 job 的 reason 里，**没有任何人读它**。
    现在 `_record_proxy_session_verdict` 负责写、这道闸负责读。

    判据是**一个 HTTP 都没发**，不是「跑完了但都失败」——后者和没拦住长得一样。
    """
    _set_proxy(db)
    proxy = active_proxy(db, ACCOUNT)
    record_check_result(db, proxy.id, ok=False, message="onevu.vanderbilt.edu")
    db.commit()

    result, log = _run_bulk_logging(db, library_id, [work_with_doi, work_with_pmid], blob_store)

    assert log == [], f"闸没拦住，已经联网了：{log}"
    assert (result.job.status, result.job.reason) == ("failed", REASON_PROXY_NOT_SIGNED_IN)
    assert result.job.counts == {"total": 2, "done": 0, "skipped": 0, "failed": 2, "awaiting": 0}

    # ★★ **每篇照样落一条子 job + trace，否则卡片上什么都不会变**——而网页刚
    #    承诺过「每张卡片上的状态会自己更新」。`latest_states_for_works` 是按
    #    trace 找 work_id 的，不落 trace 就算不出状态。
    assert [o.status for o in result.outcomes] == ["failed", "failed"]
    states = latest_states_for_works(
        db, account_id=ACCOUNT, work_ids=[work_with_doi, work_with_pmid]
    )
    assert sorted(states) == sorted([work_with_doi, work_with_pmid])
    for state in states.values():
        assert state.reason == REASON_PROXY_NOT_SIGNED_IN
        assert state.label == "机构代理没登录"
        assert state.kind == "proxy"  # 卡片画一条去设置页的链接
        assert state.needs_human is False  # 不是「去解决」按钮——登录不在这条任务里


def test_the_gate_leaves_a_paper_that_is_waiting_for_a_human_alone(
    db, library_id, work_with_doi, work_with_pmid, blob_store
):
    """★★ 在等人的那一篇，闸要放过 —— 否则它把「去解决」按钮埋掉。

    实跑抓到的（2026-11-03）：闸排在逐篇循环**之前**，所以绕过了循环里那道
    「这篇还有没有一条正在进行的取件任务」的检查。于是一篇卡在验证码上、只差用户
    点一下的文献，被闸记上一条更新的 `proxy_not_signed_in`，卡片按"最近一次"
    显示成「机构代理没登录」——**而那一篇和代理会话死活根本无关。**
    """
    _set_proxy(db)
    # 让 work_with_doi 停在「等你点一下验证码」上。**要两次观察**：配了代理的情况下
    # 第一次撞验证码会先「换代理再试一次」（`proxy_retry`），这时候它还是 running；
    # 代理那一跳也被挡住，才轮到「叫人来点」。落地主机故意留在代理域里，不然会先
    # 命中「被踢出去」那条强证据、判成代理没登录。
    parked = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, parked, {"url": CAPTCHA_URL, "has_captcha": True}, account_id=ACCOUNT)
    next_command_for_job(db, parked, account_id=ACCOUNT)
    record_observation(
        db, parked,
        {"url": "https://example-com.proxy.library.vanderbilt.edu/cdn-cgi/challenge",
         "has_captcha": True},
        account_id=ACCOUNT,
    )
    assert get_job(db, parked).status == "blocked", "前提：它得真停在等人上"

    proxy = active_proxy(db, ACCOUNT)
    record_check_result(db, proxy.id, ok=False, message="onevu.vanderbilt.edu")
    db.commit()

    result, log = _run_bulk_logging(db, library_id, [work_with_doi, work_with_pmid], blob_store)

    assert log == []
    assert result.job.counts == {"total": 2, "done": 0, "skipped": 1, "failed": 1, "awaiting": 0}
    by_work = {o.work_id: o for o in result.outcomes}
    assert by_work[work_with_doi].status == "skipped"
    assert by_work[work_with_doi].job_id == parked, "指回原来那条，不是新开一条"
    assert by_work[work_with_pmid].status == "failed"

    # 卡片上那一篇还是「需要人机验证」，按钮没被埋掉。
    states = latest_states_for_works(
        db, account_id=ACCOUNT, work_ids=[work_with_doi, work_with_pmid]
    )
    assert states[work_with_doi].needs_human is True
    assert states[work_with_doi].label == "需要人机验证"
    assert states[work_with_pmid].label == "机构代理没登录"


def test_a_proxy_that_was_never_tested_does_not_stop_anything(
    db, library_id, work_with_doi, blob_store
):
    """★★ **判据必须是 `is False`，不能写成 `not ...`。**

    没测过的时候 `last_check_ok` 是 `None`，而 `not None` 为真——写成 `not` 会把
    一个刚配好代理、还没点过「测一下」的账号整批拦死，而且报的是「代理没登录」，
    和真相正好相反。

    这一条是三条里唯一能把那个写法咬住的。
    """
    _set_proxy(db)
    assert active_proxy(db, ACCOUNT).last_check_ok is None, "前提：这条代理还没测过"

    result, log = _run_bulk_logging(db, library_id, [work_with_doi], blob_store)

    assert log != [], "没测过不是「已知是死的」，不该拦"
    assert result.job.status == "succeeded"


def test_every_later_batch_reads_the_same_fact_and_stops_too(
    db, library_id, work_with_doi, work_with_pmid, blob_store
):
    """★ 后面那些批**不需要额外机制**就一起拦住了。

    上一轮排了 25 批。如果闸只是「本批连续失败 N 篇就停」，那停的只是第一批，
    后面 24 批各自还要再烧 N 篇才停。闸读的是**持久事实**，所以每一批开跑时都
    读到同一笔——秒级失败。

    这里排两批（`FULLTEXT_BATCH_SIZE` 以内选中不会被切，所以手工排两次），
    在**第一批跑完之后**才把会话判死，于是第一批正常、第二批一篇不取。
    """
    _set_proxy(db)
    first, log1 = _run_bulk_logging(db, library_id, [work_with_doi], blob_store)
    assert (first.job.status, log1 != []) == ("succeeded", True), "前提：第一批得是正常跑完的"

    proxy = active_proxy(db, ACCOUNT)
    record_check_result(db, proxy.id, ok=False, message="onevu.vanderbilt.edu")
    db.commit()

    second, log2 = _run_bulk_logging(db, library_id, [work_with_pmid], blob_store)
    assert log2 == [], f"第二批没被拦住：{log2}"
    assert (second.job.status, second.job.reason) == ("failed", REASON_PROXY_NOT_SIGNED_IN)


def test_bulk_survives_a_work_deleted_after_it_was_queued(
    db, library_id, work_with_doi, work_with_pmid, blob_store
):
    """★★ 排队化**新开**了一个时间窗：排队到真跑之间，文献可以被 `rm` 软删掉。

    那时候 `_pdf_filename` 里的 `get_work` 会抛 `WorkNotFound`——而它是在**存附件
    那一步**才被调到的，也就是"PDF 都下完了"之后。`WorkNotFound` 继承
    `NotFound`/`AppError`，**不是** `ValueError`，所以同步那版（一个 try 都没有）
    照搬过来的话它会把整条 job 炸掉：20 篇里第 3 篇被删了，后面 17 篇一篇都不跑。

    同一个洞 2026-10-29 在 `features/metadata_lookup` 那条上是**实跑**抓到的
    （§76.9②），这条是照着那次的教训先堵的。

    承重的是**后面那篇照样跑完**——只断言父 job 收成 failed 的话，"整条炸掉"
    也是 failed。
    """
    from domain.works import soft_delete_work

    enqueue_bulk_fulltext(
        db, account_id=ACCOUNT, library_id=library_id,
        work_ids=[work_with_doi, work_with_pmid],
    )
    soft_delete_work(db, work_with_doi)   # 排完队之后它进了回收站
    db.commit()

    result = run_bulk_fulltext_job(
        db, _claim_bulk(db), blob_store=blob_store, transport=_transport()
    )

    assert result.job.status == "failed"
    by_work = {o.work_id: o for o in result.outcomes}
    assert by_work[work_with_doi].status == "failed"
    # ★ 这一句才是"没被整条炸掉"的证据
    assert by_work[work_with_pmid].status == "succeeded"
    assert result.job.counts["failed"] == 1 and result.job.counts["done"] == 1
    # 炸掉的那一篇也落了一条子 job（"这篇在排队期间没了"是个要能回查的结论）
    assert get_job(db, by_work[work_with_doi].job_id).status == "failed"
    # ★ **这一条才是僵尸 job 的回归断言。** `initiate_fulltext_download` 自己先
    # 建的那条原始 job（不是上面 `by_work[...].job_id` 这条——那条是
    # `run_bulk_fulltext_job` 的 except 分支另开的替补）在 `WorkNotFound` 抛出
    # 之前就已经提交成了 `running`。没有这条异常安全网的话，它会永久停在
    # running 上——`leased_until` 按"自己在同步跑"的设计是 NULL，
    # `expire_overdue_jobs` 不扫它，谁都捞不回来。
    assert all(
        j.status != "running" for j in list_jobs(db, account_id=ACCOUNT, kind=JOB_KIND_FULLTEXT)
    ), "有条取件 job 永久卡在 running 上 —— 排队到真跑之间文献被删时建的那条原始 job"


def test_the_handler_survives_a_job_with_no_work_ids(db, library_id, blob_store):
    """payload 里一篇都没有的那条 job 跑起来 → succeeded，不报错。

    ★ **2026-11-02 改了它的来路，因为它原来问的问题已经没有了。**
    原来叫 `test_bulk_empty_selection`，走 `enqueue_bulk_fulltext(..., work_ids=[])`。
    切批之后「N 篇 → ceil(N/20) 条」对 0 的答案是 **0 条 job**（见
    `test_selecting_nothing_queues_nothing`），所以那条路再也造不出这种 job——
    照原样留着的话它量的是一个不可达的状态。

    但这个状态**仍然可达**，只是来路换了：**今天之前排的队**里可能就有空 payload
    的 job（和下面那条「老 payload 里还留着 `escalate_to_extension`」同一类）。
    worker 捡起它来必须跑完，而不是炸在 handler 里——炸了的话这条 job 会停在
    `running` 直到租约过期，然后被标成 `worker_lost`，看着像"跑着跑着自己失败了"。

    所以这条测试**直接造 job**，不经过 `enqueue`：判据要跟着它量得到的那一层走。
    """
    from domain.jobs import create_job

    job = create_job(
        db, account_id=ACCOUNT, kind=JOB_KIND_BULK_FULLTEXT, library_id=library_id,
        counts={"total": 0, "done": 0, "skipped": 0, "failed": 0, "awaiting": 0},
        payload={"work_ids": []},
    )
    db.commit()
    assert job.status == "queued"

    result = run_bulk_fulltext_job(
        db, _claim_bulk(db), blob_store=blob_store, transport=_transport()
    )

    assert result.job.status == "succeeded"
    assert result.job.counts == {"total": 0, "done": 0, "skipped": 0, "failed": 0, "awaiting": 0}
    assert result.outcomes == ()


# ── 扩展回传那条路径 ─────────────────────────────────────────────────────


def test_record_upload_stores_attachment(db, library_id, work_with_doi, blob_store):
    """扩展带着用户登录态取到 PDF 再回传——和自动流水线是两条取件路径，
    落盘这一段共用。
    """
    from domain.attachments import list_attachments_for_work
    from domain.jobs import create_job, transition

    job = create_job(db, account_id=ACCOUNT, kind="fulltext", library_id=library_id)
    transition(db, job.id, "running", allowed=FULLTEXT_TRANSITIONS)
    from domain.traces.service import create_trace

    create_trace(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_with_doi,
        job_id=job.id,
        source_url=ARTICLE_URL,
    )

    record_upload(db, job.id, PDF_BYTES, "extension.pdf", blob_store, account_id=ACCOUNT)

    assert get_job(db, job.id).status == "succeeded"
    attachments = list_attachments_for_work(db, work_with_doi)
    assert [a.filename for a in attachments] == ["extension.pdf"]
    assert blob_store.exists(attachments[0].digest)


def test_record_upload_rejects_non_pdf(db, library_id, work_with_doi, blob_store):
    """回传的字节过不了 fileprobe → job failed，不挂附件。之前这条分支
    `transition` 漏了必填的 `allowed=`，一走就 TypeError。
    """
    from domain.attachments import list_attachments_for_work
    from domain.jobs import create_job, transition
    from domain.traces.service import create_trace

    job = create_job(db, account_id=ACCOUNT, kind="fulltext", library_id=library_id)
    transition(db, job.id, "running", allowed=FULLTEXT_TRANSITIONS)
    create_trace(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_with_doi,
        job_id=job.id,
        source_url=ARTICLE_URL,
    )

    record_upload(
        db, job.id, b"<html>not a pdf</html>", "fake.pdf", blob_store, account_id=ACCOUNT
    )

    assert get_job(db, job.id).status == "failed"
    assert list_attachments_for_work(db, work_with_doi) == []


def test_record_upload_on_an_already_terminal_job_does_not_crash_on_a_late_bad_upload(
    db, library_id, work_with_doi, blob_store
):
    """耐心钟已经把这条 job 判成终态之后，扩展才迟迟回传——这次回传本身还是
    坏的（校验不过）。不该抛 `InvalidTransition`：这条 race 原来只在"迟到的是
    好结果"那一个方向补了判断（见 `_transition_if_not_terminal`），"迟到的是
    坏结果"这个方向的两个分支（这里测的是校验不过；trace 丢了那个分支同理）
    还在直接调 `transition`，一样会在终态上硬切、炸出异常。
    """
    from domain.attachments import list_attachments_for_work
    from domain.jobs import create_job, transition
    from domain.traces.service import create_trace

    job = create_job(db, account_id=ACCOUNT, kind="fulltext", library_id=library_id)
    transition(db, job.id, "running", allowed=FULLTEXT_TRANSITIONS)
    create_trace(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_with_doi,
        job_id=job.id, source_url=ARTICLE_URL,
    )
    transition(db, job.id, "failed", reason="waited_too_long", allowed=FULLTEXT_TRANSITIONS)
    db.commit()

    record_upload(
        db, job.id, b"<html>not a pdf</html>", "fake.pdf", blob_store, account_id=ACCOUNT
    )

    stored = get_job(db, job.id)
    assert stored.status == "failed"
    assert stored.reason == "waited_too_long"  # 没被这趟迟到的坏结果改写
    assert list_attachments_for_work(db, work_with_doi) == []


def test_record_upload_on_an_already_terminal_job_does_not_crash_when_the_trace_is_gone(
    db, library_id, work_with_doi, blob_store
):
    """同一条 race 的另一半：job 已经终态，而且这次压根找不到 trace。"""
    from domain.jobs import create_job, transition

    job = create_job(db, account_id=ACCOUNT, kind="fulltext", library_id=library_id)
    transition(db, job.id, "running", allowed=FULLTEXT_TRANSITIONS)
    transition(db, job.id, "failed", reason="waited_too_long", allowed=FULLTEXT_TRANSITIONS)
    db.commit()

    record_upload(db, job.id, PDF_BYTES, "extension.pdf", blob_store, account_id=ACCOUNT)

    stored = get_job(db, job.id)
    assert stored.status == "failed"
    assert stored.reason == "waited_too_long"


def test_record_observation_appends_a_trace_step(db, library_id, work_with_doi, blob_store):
    from domain.jobs import create_job
    from domain.traces.service import create_trace, get_trace

    job = create_job(db, account_id=ACCOUNT, kind="fulltext", library_id=library_id)
    trace = create_trace(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_with_doi,
        job_id=job.id,
        source_url=ARTICLE_URL,
    )

    record_observation(db, job.id, {"url": "https://x/", "title": "Sign in"}, account_id=ACCOUNT)

    steps = get_trace(db, trace.id).steps
    assert [s.step_type for s in steps] == ["observation"]


# ── 已经有 PDF 的那几篇 ──────────────────────────────────────────────────


def test_second_run_skips_instead_of_duplicating_the_attachment(
    db, library_id, work_with_doi, blob_store
):
    """同一批选中项点两次批量下载，第二次必须跳过——否则每篇会再多挂一份
    一模一样的附件（blobstore 按内容去重，字节只有一份，但 attachment 行
    会多一条，还会把原来那条 main 降级成 other）。
    """
    from domain.attachments import list_attachments_for_work

    first = initiate_fulltext_download(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_with_doi,
        blob_store=blob_store, source_url=ARTICLE_URL, transport=_transport(),
    )
    second = initiate_fulltext_download(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_with_doi,
        blob_store=blob_store, source_url=ARTICLE_URL, transport=_transport(),
    )

    assert first.status == "succeeded"
    assert second.status == "skipped"
    assert second.attachment_id == first.attachment_id
    assert get_job(db, second.job_id).status == "succeeded"
    assert len(list_attachments_for_work(db, work_with_doi)) == 1


def test_one_work_can_only_have_one_running_job(db, library_id, work_with_doi, blob_store):
    """同一篇在跑的取件任务只许有一条。

    两条并行跑同一篇，每条都会让扩展去开一次这篇文章的页面——用户的浏览器里
    就堆出好几个同一篇的标签页（实测，他第一眼就看出来了）；两条都跑完还会挂
    两份字节完全相同的附件，把先前那条 main 降级成 other。
    """
    first = _park(db, library_id, work_with_doi, blob_store)
    second = _park(db, library_id, work_with_doi, blob_store)

    assert first.status == "awaiting_extension"
    assert second.status == "skipped"
    assert second.job_id == first.job_id  # 指回那条在跑的，不是新开一条
    # 扩展那边也只看到一条，所以只会开一个标签页。
    assert [job.job_id for job in list_pending_for_extension(db, account_id=ACCOUNT)] == [
        first.job_id
    ]


def test_a_cancelled_job_does_not_block_a_retry(db, library_id, work_with_doi, blob_store):
    """取消掉之后必须还能再点一次。

    "同一篇只许一条在跑"那道闸原来问的是"有没有状态"，而卡片状态现在也包含
    失败/取消掉的那次——于是取消一条再点，什么都不会发生。闸要问的是
    "**还在跑的**有没有"。
    """
    first = _park(db, library_id, work_with_doi, blob_store)
    cancel_fulltext_job(db, first.job_id, account_id=ACCOUNT)

    again = _park(db, library_id, work_with_doi, blob_store)
    assert again.status == "awaiting_extension"
    assert again.job_id != first.job_id


def test_explicit_source_url_can_force_a_refetch(db, library_id, work_with_doi, blob_store):
    """附件面板里手填来源 URL 是"换个来源重取"，不该被"已经有 PDF"挡住。"""
    from domain.attachments import list_attachments_for_work

    initiate_fulltext_download(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_with_doi,
        blob_store=blob_store, source_url=ARTICLE_URL, transport=_transport(),
    )
    again = initiate_fulltext_download(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_with_doi,
        blob_store=blob_store, source_url=ARTICLE_URL, transport=_transport(),
        skip_if_has_pdf=False,
    )

    assert again.status == "succeeded"
    attachments = list_attachments_for_work(db, work_with_doi)
    assert len(attachments) == 2
    assert [a.role for a in attachments] == ["main", "other"]


def test_an_in_flight_refetch_still_blocks_a_concurrent_duplicate_even_with_an_existing_pdf(
    db, library_id, work_with_doi, blob_store
):
    """已有 PDF 的文献手动重新抓取、还没跑完时，"同一篇只许一条在跑"这道闸
    必须照旧挡住第三条请求——不能因为这篇"已经有 PDF"就让 `latest_states_for_works`
    把这条还在跑的 job 也一起占位成 `None`。

    这条闸原来真的坏过一次：`latest_states_for_works` 对**任何**状态的 job 都做
    PDF 存在性短路（不分 running/blocked 还是 failed/cancelled），于是这里第三次
    请求读到的 `running` 是 `None`，`is_in_flight` 根本没机会被问，闸形同虚设——
    和 attachment 8/9 那个老 bug（见闸上面的注释）同一个症状，只是触发条件换了
    "已有 PDF" 这一个新维度。
    """
    _install_extension(db)
    initiate_fulltext_download(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_with_doi,
        blob_store=blob_store, source_url=ARTICLE_URL, transport=_transport(),
    )
    refetching = initiate_fulltext_download(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_with_doi,
        blob_store=blob_store, source_url=ARTICLE_URL, transport=_transport(article=BARE_HTML),
        skip_if_has_pdf=False,
    )
    assert refetching.status == "awaiting_extension"  # 还在跑，没结束

    duplicate = initiate_fulltext_download(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_with_doi, blob_store=blob_store,
    )

    assert duplicate.status == "skipped"
    assert duplicate.job_id == refetching.job_id  # 指回那条在跑的，不是新开一条


def test_bulk_counts_skipped_separately(db, library_id, work_with_doi, blob_store):
    """批量的 counts 里 skipped 和 done 分开记——"3 篇里 2 篇本来就有 PDF"
    和"2 篇这次取到了"是两件事。
    """
    initiate_fulltext_download(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_with_doi,
        blob_store=blob_store, source_url=ARTICLE_URL, transport=_transport(),
    )

    result = _enqueue_and_run(db, library_id, [work_with_doi], blob_store)

    assert result.job.counts == {"total": 1, "done": 0, "skipped": 1, "failed": 0, "awaiting": 0}
    assert result.job.status == "succeeded"


def test_bulk_with_an_extension_hands_the_wall_to_the_browser(
    db, library_id, work_with_doi, blob_store
):
    """★★ **装了扩展的账号，批量撞墙交给浏览器**（⑥，2026-11-05 用户定）。

    这是 ⑥ 的本题。判据造得能分辨「交出去」和「当场失败」两种相反结局：

    1. 那一篇的 outcome 是 `awaiting_extension`、子 job 停在
       `running + awaiting_extension`——不是 `failed`；
    2. `counts` 算术自洽：`total == done + skipped + failed + awaiting`，
       而且 `failed == 0`（完成标准 3）。把 `awaiting` 算进 `failed` 的旧写法
       会让这一批立刻显示"批量失败"，而它正常在跑；
    3. **父 job `succeeded`**——父 job 只回答"这一批派完了吗"；
    4. ★ **批量不产生人工待办**（完成标准 4，§84 的原意）：那条子 job 的下一条
       命令是 `open_hidden`，**不是** `open_visible`。`open_visible` 只在用户点
       「去解决」之后出现，批量从不走那条。判据放在命令那一层，因为那才是
       "会不会抢用户的窗口"真正被决定的地方。
    """
    _install_extension(db)
    (job,) = enqueue_bulk_fulltext(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_with_doi]
    )
    assert "escalate_to_extension" not in (job.payload or {}), (
        "决定在跑的时候现问现答，不冻结进 payload"
    )

    result = run_bulk_fulltext_job(
        db, _claim_bulk(db), blob_store=blob_store, transport=_transport(article=BARE_HTML)
    )
    assert [o.status for o in result.outcomes] == ["awaiting_extension"], result.outcomes

    counts = result.job.counts
    assert counts["awaiting"] == 1, counts
    assert counts["failed"] == 0, counts
    assert counts["total"] == counts["done"] + counts["skipped"] + counts["failed"] + counts["awaiting"], counts
    assert result.job.status == "succeeded", (result.job.status, result.job.reason)

    #: ★ **「交给扩展了」的判据是它真出现在扩展的待办里**，不是某个 reason 字符串。
    #: `park()` 把 job 停在 `running / fetching`（`fetching` 正是 `/pending` 认的那个
    #: reason），`awaiting_extension` 只是 outcome 的状态名——拿后者去断言 job.reason
    #: 量的是我对命名的记忆，不是扩展能不能看见它（第一版就这么写错了一次）。
    (child,) = list_child_jobs(db, result.job.id)
    assert child.status == "running", (child.status, child.reason)
    pending = list_pending_for_extension(db, account_id=ACCOUNT)
    assert [j.job_id for j in pending] == [child.id], pending

    command = next_command_for_job(db, child.id, account_id=ACCOUNT)
    assert command.op == "open_hidden", command
    assert command.op != "open_visible", "批量不许抢用户的窗口"


def test_a_single_fetch_without_an_extension_fails_instead_of_parking(
    db, library_id, work_with_doi, blob_store
):
    """★ 没装扩展就**别交接**——当场失败，别停在等一个不会来的客户端。

    这条是 ⑥.b 的那个判据：「装了扩展吗」从页面 guard 搬进了
    `domain/accounts.has_browser_extension`，搬实现要把判据一起搬，
    不然就是把一条有人看着的边界改成没人看着的（§39.J17）。
    和上面那条配成一对：同样的 `BARE_HTML`、同样的调用，**只差有没有 api_token**，
    结局相反。
    """
    outcome = initiate_fulltext_download(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_with_doi,
        blob_store=blob_store,
        source_url=ARTICLE_URL,
        transport=_transport(article=BARE_HTML),
    )
    assert outcome.status == "failed", outcome
    assert get_job(db, outcome.job_id).status == "failed"


# ── 交给扩展那条路（命令循环）────────────────────────────────────────────


def _park(db, library_id, work_id, blob_store):
    """跑一次"直取撞墙 + 这个账号装着扩展"，返回停在等扩展状态的 outcome。"""
    _install_extension(db)
    return initiate_fulltext_download(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_id,
        blob_store=blob_store,
        source_url=ARTICLE_URL,
        transport=_transport(article=BARE_HTML),
    )


def test_classify_observation_is_a_pure_function():
    """"看到的算不算 gotcha"是服务端的纯函数——改这条启发式不该要求重发一版
    扩展。顺序也是规定好的：验证码压过一切，其次才看有没有 PDF 链接。
    """
    assert classify_observation({"has_captcha": True, "found_pdf_links": ["x.pdf"]}) == (
        REASON_CAPTCHA_REQUIRED
    )
    assert classify_observation({"found_pdf_links": ["x.pdf"]}) == REASON_PDF_FOUND
    assert classify_observation({"has_password_field": True}) == REASON_AUTH_REQUIRED
    # 没验证码、没 PDF、什么信号都没有 → 启发式判成"多半要机构权限"
    assert classify_observation({}) == REASON_AUTH_REQUIRED
    # **页面本身就是 PDF**：既没验证码也没有 PDF 链接，掉到上面那条兜底上就会
    # 冒出一句假的"需要机构登录"（实测过）。它排在最前面，判成"回文章页重取"。
    assert classify_observation({"is_pdf": True}) == REASON_RECHECK
    assert classify_observation({"is_pdf": True, "has_captcha": True}) == REASON_RECHECK
    # 所有验证码一视同仁 → captcha_required →「去解决」→ resume。包括
    # ElsevierCra（2026-11-09 起不再判死：用户实测自己点一下就过，见
    # test_elsevier_cra_hands_off_to_the_user）。
    assert classify_observation(
        {"has_captcha": True, "challenge_type": "ElsevierCra"}
    ) == REASON_CAPTCHA_REQUIRED
    assert classify_observation(
        {"has_captcha": True, "challenge_type": "Cloudflare"}
    ) == REASON_CAPTCHA_REQUIRED
    # cra_unsolvable 作为**历史**终态仍在册（渲染旧 trace 用），仍是不可重试的终态失败；
    # 只是 classify 不再产出它了。
    assert REASON_CRA_UNSOLVABLE in TERMINAL_FAILURES
    assert REASON_CRA_UNSOLVABLE not in RETRYABLE_FAILURE_REASONS


def test_direct_failure_parks_for_extension_instead_of_failing(
    db, library_id, work_with_doi, blob_store
):
    """允许交接时，直取撞墙**不算失败**：job 停在 running + fetching，
    trace 不 finalize（扩展接手后还要往同一条 trace 上追加步骤）。
    """
    outcome = _park(db, library_id, work_with_doi, blob_store)

    assert outcome.status == "awaiting_extension"
    job = get_job(db, outcome.job_id)
    assert job.status == "running"
    assert job.reason == REASON_FETCHING
    assert _trace_for(db, outcome.job_id).final_status == "pending"


def test_without_escalation_it_still_just_fails(db, library_id, work_with_doi, blob_store):
    """没装扩展的账号不交接——否则 job 会永远挂在 running 上没人管。"""
    outcome = initiate_fulltext_download(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_with_doi,
        blob_store=blob_store, source_url=ARTICLE_URL, transport=_transport(article=BARE_HTML),
    )
    assert outcome.status == "failed"
    assert get_job(db, outcome.job_id).status == "failed"


def test_pending_lists_only_jobs_waiting_for_the_extension(
    db, library_id, work_with_doi, work_with_pmid, blob_store
):
    parked = _park(db, library_id, work_with_doi, blob_store)
    # 这一篇直接成功，不该出现在待办里
    initiate_fulltext_download(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_with_pmid,
        blob_store=blob_store, source_url=ARTICLE_URL, transport=_transport(),
    )

    pending = list_pending_for_extension(db, account_id=ACCOUNT)

    assert [p.job_id for p in pending] == [parked.job_id]
    assert pending[0].work_id == work_with_doi
    assert pending[0].source_url == ARTICLE_URL
    assert pending[0].reason in EXTENSION_REASONS


def test_pending_does_not_leak_other_accounts(db, library_id, work_with_doi, blob_store):
    _park(db, library_id, work_with_doi, blob_store)
    assert list_pending_for_extension(db, account_id=ACCOUNT + 1) == ()


def test_command_loop_walks_the_designed_path(db, library_id, work_with_doi, blob_store):
    """按设计文档那张状态表走一遍，含"用户点了按钮才弹窗"这一道闸：

    fetching → open_hidden → 观察到验证码 → **停下等用户点** → 用户点
    → open_visible → 等人期间是 wait → 人解完（观察干净了）→ 关掉那页重开
    文章页（open_hidden + fresh）→ 这次观察到 PDF → fetch。
    """
    parked = _park(db, library_id, work_with_doi, blob_store)
    job_id = parked.job_id

    first = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert (first.op, first.url) == ("open_hidden", ARTICLE_URL)

    record_observation(
        db, job_id, {"url": CAPTCHA_URL, "title": "Just a moment...", "has_captcha": True},
        account_id=ACCOUNT,
    )
    assert get_job(db, job_id).reason == REASON_CAPTCHA_REQUIRED

    # 球在用户那边：扩展什么都不做，这条任务也不在 /pending 里空转。
    parked_command = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert (parked_command.op, parked_command.hint) == ("wait", "needs_human")
    assert list_pending_for_extension(db, account_id=ACCOUNT) == ()

    # 用户在卡片上点了「去解决」。
    request_resume(db, job_id, account_id=ACCOUNT)
    assert get_job(db, job_id).reason == REASON_RESUME_REQUESTED
    assert [p.job_id for p in list_pending_for_extension(db, account_id=ACCOUNT)] == [job_id]

    visible = next_command_for_job(db, job_id, account_id=ACCOUNT)
    # 弹的是**挡路的那一页**，不是文章页。
    assert (visible.op, visible.hint, visible.url) == ("open_visible", "gotcha", CAPTCHA_URL)
    assert get_job(db, job_id).reason == REASON_AWAITING_RESUME

    waiting = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert (waiting.op, waiting.hint) == ("wait", "awaiting_resume")

    # 还在解：状态不动，否则卡片上又会冒出一个「去解决」。
    record_observation(
        db, job_id, {"url": CAPTCHA_URL, "title": "Just a moment...", "has_captcha": True},
        account_id=ACCOUNT,
    )
    assert get_job(db, job_id).reason == REASON_AWAITING_RESUME

    # 解完了：先关掉那一页、带着新 cookie 重开文章页，**不在那一页上就地下结论**。
    record_observation(db, job_id, {"url": CAPTCHA_URL, "title": "smiMAD"}, account_id=ACCOUNT)
    assert get_job(db, job_id).reason == REASON_RECHECK

    reopen = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert (reopen.op, reopen.url, reopen.hint) == ("open_hidden", ARTICLE_URL, "fresh")
    assert get_job(db, job_id).reason == REASON_FETCHING

    record_observation(
        db, job_id,
        {"url": ARTICLE_URL, "title": "smiMAD", "found_pdf_links": [PDF_URL]},
        account_id=ACCOUNT,
    )
    assert get_job(db, job_id).reason == REASON_PDF_FOUND

    fetch = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert (fetch.op, fetch.url) == ("fetch", PDF_URL)


def test_request_resume_re_establishes_a_lease_instead_of_leaving_the_job_unleased(
    db, library_id, work_with_doi, blob_store
):
    """用户点「去解决」之后，这条 job 离开 `blocked`——`domain.jobs.transition`
    离开 `blocked` 时无条件清掉 `leased_until`（那段"等人点按钮"的耐心是上一段
    的）。如果这里不重新给一个新的，job 就会变成一条没有任何租约的 `running`：
    扩展理应马上接手，但"扩展会不会真的接手"本身不是能保证的事（用户点了按钮
    之后关掉了浏览器、或者扩展刚好被停用）——不重新上锁的话，`expire_overdue_jobs`
    永远扫不到它，变成一条谁都捞不回的僵尸任务，和 `park()` 当初加
    `PATIENCE_FOR_EXTENSION_SECONDS` 要堵的是同一个洞。
    """
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(
        db, job_id, {"url": CAPTCHA_URL, "title": "Just a moment...", "has_captcha": True},
        account_id=ACCOUNT,
    )
    assert get_job(db, job_id).status == "blocked"

    request_resume(db, job_id, account_id=ACCOUNT)

    job = get_job(db, job_id)
    assert job.status == "running"
    assert job.leased_until is not None


def test_proxy_url_fills_the_template():
    """模板形态抄的是真实 Paperpile 设置页（Vanderbilt 那条就长这样）。"""
    # 不编码——Paperpile 的 getLoginUrl 就是直接 replace（从它扩展源码里读的）
    assert proxy_url("https://academic.oup.com/a?b=1", VU_PROXY) == (
        "http://proxy.library.vanderbilt.edu/login?url=https://academic.oup.com/a?b=1"
    )
    # 已经在代理里了（落地主机形如 academic-oup-com.<代理域>）就别套娃
    assert proxy_url("https://academic-oup-com.proxy.library.vanderbilt.edu/a", VU_PROXY) is None
    assert proxy_url("https://academic.oup.com/a", "") is None
    assert proxy_url("https://academic.oup.com/a", "没有占位符") is None
    assert proxy_url("", VU_PROXY) is None


def test_no_pdf_tries_the_proxy_before_bothering_the_user(
    db, library_id, work_with_doi, blob_store
):
    """没验证码也没找到 PDF 时，**先用机构代理再开一次**，别急着叫人去登录。

    用户定的顺序：很多情况下（OA 文章、学校订了的刊）代理一开就看见全文了，
    根本不需要人动手；真要登录的话，代理会把你丢到学校登录页，那时候再出按钮，
    而且按钮打开的是**代理地址**——用户在那儿登一次就够，不用猜去哪个站点登。
    """
    _set_proxy(db)
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id

    # 文章页：没验证码、没 PDF 链接 → 不该直接判"要登录"
    record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT)
    assert get_job(db, job_id).reason == REASON_PROXY_RETRY

    command = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert command.op == "open_hidden"
    assert command.url == "http://proxy.library.vanderbilt.edu/login?url=" + ARTICLE_URL
    assert command.hint == "fresh"

    # 代理页上找到了 PDF → 正常往下走，用户全程没被打扰
    record_observation(
        db, job_id, {"url": command.url, "found_pdf_links": [PDF_URL]}, account_id=ACCOUNT
    )
    assert get_job(db, job_id).reason == REASON_PDF_FOUND


def test_a_captcha_tries_the_proxy_before_asking_the_user_to_solve_it(
    db, library_id, work_with_doi, blob_store
):
    """撞上验证码也先试代理：代理是从学校服务器去取的，Cloudflare 那道关多半
    根本不出现。不先试的话 OUP/Wiley 这类套着 CF 的站点**每篇都要人点一次**。
    """
    _set_proxy(db)
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id

    record_observation(db, job_id, {"url": CAPTCHA_URL, "has_captcha": True}, account_id=ACCOUNT)
    assert get_job(db, job_id).reason == REASON_PROXY_RETRY

    proxied = next_command_for_job(db, job_id, account_id=ACCOUNT).url
    # 代理上还是验证码 → 这才轮到人
    record_observation(db, job_id, {"url": proxied, "has_captcha": True}, account_id=ACCOUNT)
    assert get_job(db, job_id).reason == REASON_CAPTCHA_REQUIRED


def test_resume_opens_the_rewritten_landing_page_even_when_its_query_is_redacted(
    db, library_id, work_with_doi, blob_store
):
    """撞上验证码那一页的地址如果带 query（真实文章链接几乎都带，尤其换过代理
    之后），存进 trace 时 `caps/redact` 会把 query 换成 `?<redacted>`——但
    host/path 没被动（`redact_url(keep="path")`）。「去解决」该弹的是**那一页
    本身**（代理改写过主机名之后落地的那一页），砍掉查不到的 query 就够用，
    不该整条地址都不要、退化成重新走一遍登录（见下面两个病史）。

    病史一（2026-11-09，PMID 41309196 第一次实测）：整条地址一见占位符就拒收，
    退到 `trace.source_url`——裸 DOI 链接，没走代理，看到的还是没权限那版，
    验证码都遇不到。

    病史二（同一天，job 4074，第一次修完之后又实测踩中）：改成退到
    `_current_target_url`（`proxy.library.vanderbilt.edu/login?url=…`）之后，
    弹出来的是代理的**登录入口**而不是验证码卡住的那一页——EZproxy 没能在这一轮
    里把它重新带回改写过主机名的落地页，复查两轮都还停在 `…/login`，验证码
    没再出现。弹"卡住的那一页"本身，而不是让它重新跑一遍从登录开始的整条链路，
    才是对的。
    """
    _set_proxy(db)
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id

    record_observation(db, job_id, {"url": CAPTCHA_URL, "has_captcha": True}, account_id=ACCOUNT)
    assert get_job(db, job_id).reason == REASON_PROXY_RETRY
    next_command_for_job(db, job_id, account_id=ACCOUNT)

    # 代理把我们带到了**改写过主机名**的出版商落地页（EZproxy 的套路：
    # `example.com` → `example-com.<代理域>`），那一页也是验证码——地址带 query
    # （真实场景里是一次性 `?token=…`），存进 trace 会被脱敏成 `?<redacted>`。
    landed_url = "https://example-com.proxy.library.vanderbilt.edu/cdn-cgi/challenge?token=abc123"
    record_observation(db, job_id, {"url": landed_url, "has_captcha": True}, account_id=ACCOUNT)
    assert get_job(db, job_id).reason == REASON_CAPTCHA_REQUIRED

    request_resume(db, job_id, account_id=ACCOUNT)
    opened = next_command_for_job(db, job_id, account_id=ACCOUNT)
    # 就是那一页本身（query 被砍掉），不是裸文章链接，也不是代理登录入口。
    assert opened.url == "https://example-com.proxy.library.vanderbilt.edu/cdn-cgi/challenge"
    assert opened.url != ARTICLE_URL
    assert "/login" not in opened.url


def test_a_fake_pdf_link_falls_back_to_the_proxy_instead_of_giving_up(
    db, library_id, work_with_doi, blob_store
):
    """页面上那条 PDF 链接是假的、取不到字节 → **先把机构代理试了再说**。

    实测（Nature Neuroscience / Science 的付费墙文章）：文章页上**有**
    `citation_pdf_url`，于是 `classify_observation` 直接判 `pdf_found`，根本走不到
    `_next_step_when_blocked` 那棵"要不要换代理"的决策树；而那个链接回的是付费墙
    HTML、它的 `citation_pdf_url` 又指向自己，扩展原地成环。结果是连试三次报
    `fetch_exhausted`，**一次代理都没试过**——而经代理取恰恰是能成的。
    """
    _set_proxy(db)
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(
        db, job_id, {"url": ARTICLE_URL, "found_pdf_links": [PDF_URL]}, account_id=ACCOUNT
    )
    assert get_job(db, job_id).reason == REASON_PDF_FOUND

    # 额度用完之前，一直是 fetch。
    for _ in range(3):
        assert next_command_for_job(db, job_id, account_id=ACCOUNT).op == "fetch"

    # 用完了：不是直接失败，而是**当场**换代理从头来一遍（不回一个 wait 让扩展白跑一轮）。
    proxied = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert (proxied.op, proxied.hint) == ("open_hidden", "fresh")
    assert proxied.url.startswith(VU_PROXY.split("$@")[0])
    assert get_job(db, job_id).reason == REASON_FETCHING  # 回到"等扩展去开那一页"


def test_proxy_that_bounces_us_to_sso_is_a_dead_end_not_a_waiting_room(
    db, library_id, work_with_doi, blob_store
):
    """代理试过一次就不再试；被踢到学校的登录页 = 代理没登录 → **直接收尾**。

    2026-10-14 按用户要求改的（原来这里是停在 `auth_required` 等他点按钮、然后
    在流程里走完 SSO）：代理登录是**账号级的一次性设置**，登一次所有文章都通，
    所以该把人指到设置页去，而不是把这一篇吊着等他。真实 Paperpile 也是这样——
    卡片上只写一句 `Not signed in to proxy`，登录在 Proxy connection 那一页。
    """
    _set_proxy(db)
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT)
    next_command_for_job(db, job_id, account_id=ACCOUNT)  # 换代理再开一次

    # 代理把我们踢到学校的 SSO 登录页（**另一个主机**）。注意这里既没有密码框也
    # 没有 "Sign in" 字样：OneVU 第一步只问用户名、按钮写的是 Next——只能靠
    # "落地在哪儿"来判（实测 job 121）。
    record_observation(
        db, job_id, {"url": "https://onevu.vanderbilt.edu/app/x/sso/saml"}, account_id=ACCOUNT
    )
    job = get_job(db, job_id)
    assert (job.status, job.reason) == ("failed", REASON_PROXY_NOT_SIGNED_IN)
    # 球不在扩展手里，也不在"等他点一下"的状态里——这条任务结束了。
    assert list_pending_for_extension(db, account_id=ACCOUNT) == ()

    state = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])[work_with_doi]
    assert state.kind == "proxy"  # 卡片画的是一条去设置页的链接，不是「去解决」按钮
    assert state.needs_human is False
    assert state.label == "机构代理没登录（卡在 onevu.vanderbilt.edu/app/x/sso/saml）"


# ── ①.b 「代理会话此刻通不通」只有一个住处，而且只有强证据能写它 ──────────
#
# 上一轮实跑 175 篇白跑，病根不是没地方记这个事实——`download_proxy` 上的
# `last_check_*` 一直在那儿、设置页也一直在读它——而是**取件撞墙时谁都不往那里
# 写**。下面四条把「谁有资格写」钉住，四条必须一起看才看得出判据：
# 两条强证据（两个方向）+ 两条看着像证据其实不是的。


def test_a_proxy_that_bounces_us_records_the_session_as_dead(
    db, library_id, work_with_doi, blob_store
):
    """★ 强证据（`ok=False`）：套了代理还被踢到别的主机 → 写进唯一的住处。

    判据是**落地在哪儿**，不是页面上有什么字。写下来之后，批量那道闸和设置页
    读的是同一笔，所以不会出现「这一篇说代理死了、设置页还写着通了」。
    """
    _set_proxy(db)
    assert proxy_test_status(db, ACCOUNT).tested_at == "", "前提：这个账号还没测过"

    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT)
    next_command_for_job(db, job_id, account_id=ACCOUNT)  # 换到代理那条路
    record_observation(
        db, job_id, {"url": "https://onevu.vanderbilt.edu/app/x/sso/saml"}, account_id=ACCOUNT
    )

    assert get_job(db, job_id).reason == REASON_PROXY_NOT_SIGNED_IN
    status = proxy_test_status(db, ACCOUNT)
    assert status.ok is False
    assert status.tested_at != "", "撞墙这一下本身就是一次实测，必须留下时间"
    assert status.landed_host == "onevu.vanderbilt.edu", "存的是落地主机名"


def test_stopping_on_the_proxys_own_login_page_also_condemns_the_session(
    db, library_id, work_with_doi, blob_store
):
    """★★ 强证据的**第二种形状**：还在代理域里，但停在代理自己的 `/login` 上。

    2026-11-06 ⑦ 实跑撞到并量到的真实死法：会话死掉之后取
    `www-sciencedirect-com.proxy…/article/…`，回 200 / 1584 字节，落地
    **`login.proxy.library.vanderbilt.edu/login`**（标题 `Shibboleth
    Authentication Request`）。那个主机**在**代理域里（是它的子域），所以
    只认「被踢出代理域」那一种形状的话，**这一整类死法量不到** —— 实测后果：
    36 篇各自报了「代理没登录」，全局结论却从来没被写过，于是批量那道闸
    一直开着，245 篇照旧往死会话上撞。

    ★ 它仍然是**强**证据：不看页面文字（文字那条有 PubMed 假阳性），只看
      落地路径是不是代理自己的 `/login`。会话活着时我们不会停在那儿。
    """
    _set_proxy(db)
    assert proxy_test_status(db, ACCOUNT).tested_at == "", "前提：这个账号还没测过"

    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT)
    next_command_for_job(db, job_id, account_id=ACCOUNT)  # 换到代理那条路
    record_observation(
        db, job_id,
        {"url": "https://login.proxy.library.vanderbilt.edu/login"},
        account_id=ACCOUNT,
    )

    assert get_job(db, job_id).reason == REASON_PROXY_NOT_SIGNED_IN
    status = proxy_test_status(db, ACCOUNT)
    assert status.ok is False, "停在代理自己的登录页 = 强证据，必须写全局结论"
    assert status.tested_at != ""


def test_a_proxy_passthrough_to_an_outside_origin_does_not_condemn_the_session(
    db, library_id, work_with_doi, blob_store
):
    """★ 看着像证据其实不是：套了代理却落在**别的出版商源站**上。

    2026-11-06 ⑦ **第二次**实跑的病根：EZproxy 对没配 stanza 的主机 / OA 主机
    不改写、直接放行回源。一篇 aging-us 落在裸 `www.aging-us.com`，`off_proxy`
    为真，旧代码据此写了全局 `ok=False`，把同批另外 228 篇连坐秒失败——而代理
    会话其实活着（探针当时仍落在 `onlinelibrary-wiley-com.proxy…`）。

    判据：落地主机和代理**不同注册域**、也不像 IdP → 不是会话死了，**不写全局
    结论**，这一篇往下走正常判断（这里既没 PDF 也没墙 → pdf_not_found）。
    """
    _set_proxy(db)
    assert proxy_test_status(db, ACCOUNT).tested_at == "", "前提：这个账号还没测过"

    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT)
    next_command_for_job(db, job_id, account_id=ACCOUNT)  # 换到代理那条路
    # EZproxy 放行回源：落在裸出版商主机上，不是本校 IdP。
    record_observation(
        db, job_id,
        {"url": "https://www.aging-us.com/article/12345/text"},
        account_id=ACCOUNT,
    )

    assert get_job(db, job_id).reason != REASON_PROXY_NOT_SIGNED_IN, (
        "放行回源 ≠ 会话死了，不能判成「代理没登录」"
    )
    # ★ 全局结论**一个字节都没被写过**才是对的：`last_check_ok` 仍是 None（没测过），
    #   而不是被这一下写成 False 连坐整批。（设置页读出来的 `ok` 本来就是 bool(None)=
    #   False，所以不能拿它判——要看那笔持久事实有没有被动过。）
    assert active_proxy(db, ACCOUNT).last_check_ok is None, (
        "放行回源不是强证据，不许写全局结论"
    )
    status = proxy_test_status(db, ACCOUNT)
    assert status.tested_at == "", "这一下根本不是一次代理实测，不该留下时间戳"
    assert status.landed_host == "", "没测过就不该有落地主机"


def test_a_dead_session_stops_handing_work_to_the_extension(
    db, library_id, work_with_doi, blob_store
):
    """★★ 闸从「批级」下沉到「命令级」（2026-11-06 ⑦ 实跑之后加的）。

    ①.c 那道闸只在**批开跑**时读一次。那在写下它的时候够用——当时批量在
    handler 里逐篇取。**⑥ 把批量改成「秒级派件 + 扩展慢慢取」之后前提没了**：
    实测 13 批 245 篇几分钟内全派完，之后两个多小时的实际取件没有任何闸守着，
    会话死掉之后 201 篇还挂在扩展手上一篇篇往死会话上撞。

    所以同一笔持久事实要在**派命令**这一层也读一次。判据是**扩展被告知停手**
    （`op == "fail"`），而不是「跑完了但都失败」——后者和没拦住长得一样。
    """
    _set_proxy(db)
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id

    # 前提：闸没关的时候，它本来是会派活的
    before = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert before.op != "fail", ("前提不成立：闸还没关就不派活了，"
                                 "那下面那条断言量到的是别的东西（%s）" % before.op)

    proxy = active_proxy(db, ACCOUNT)
    record_check_result(db, proxy.id, ok=False, message="login.proxy.library.vanderbilt.edu/login")
    db.commit()

    after = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert after.op == "fail", "会话已知是死的，不许再给扩展派活（拿到的是 %s）" % after.op
    assert after.reason == REASON_PROXY_NOT_SIGNED_IN
    job = get_job(db, job_id)
    assert (job.status, job.reason) == ("failed", REASON_PROXY_NOT_SIGNED_IN), \
        "不能只告诉扩展停手、自己还挂在 running 上——那会一直占着耐心钟"


def test_a_login_looking_page_does_not_condemn_the_whole_session(
    db, library_id, work_with_doi, blob_store
):
    """★★ 弱证据（页面上有密码框）**只判这一篇，不写全局结论**。

    为什么必须分开：这条启发式有实测过的假阳性——PubMed 页上常驻的那个 NCBI
    「Log in」链接就能让 `has_auth_prompt` 为真。如果它也有资格写全局结论，
    **一篇假阳性就能把后面几百篇全停掉**。

    注意这一篇的 reason 和上面那条**一模一样**（都是 `proxy_not_signed_in`），
    区别只在证据强度——所以不能拿 reason 当「要不要写全局」的判据。
    """
    _set_proxy(db)
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT)
    next_command_for_job(db, job_id, account_id=ACCOUNT)

    # 落地**还在代理域里**（所以不是「被踢出去」那条强证据），但页面上有密码框。
    record_observation(
        db, job_id,
        {"url": "https://example-com.proxy.library.vanderbilt.edu/article", "has_password_field": True},
        account_id=ACCOUNT,
    )

    assert get_job(db, job_id).reason == REASON_PROXY_NOT_SIGNED_IN, "这一篇照样判没登录"
    assert proxy_test_status(db, ACCOUNT).tested_at == "", "但它没资格动全局结论"


def _on_the_proxy_hop(db, library_id, work_id, blob_store):
    """走到"代理那一跳刚发出去"，返回 (job_id, 代理登录地址)。"""
    _set_proxy(db)
    job_id = _park(db, library_id, work_id, blob_store).job_id
    record_observation(db, job_id, {"url": ARTICLE_URL, "has_captcha": True}, account_id=ACCOUNT)
    return job_id, next_command_for_job(db, job_id, account_id=ACCOUNT).url


def _interstitial(url):
    """trace 1992/1993 那张页的形状。"""
    return {"url": url, "title": "Shibboleth Authentication Request", "has_auth_prompt": True}


def test_the_proxys_auth_interstitial_is_looked_at_again_before_any_verdict(
    db, library_id, work_with_doi, blob_store
):
    """还停在自己打开的代理登录地址上的中间页 → 不下结论，叫扩展跑完它再看。"""
    job_id, proxied = _on_the_proxy_hop(db, library_id, work_with_doi, blob_store)
    record_observation(db, job_id, _interstitial(proxied), account_id=ACCOUNT)

    job = get_job(db, job_id)
    assert (job.status, job.reason) == ("running", REASON_PROXY_SETTLE)
    assert [p.job_id for p in list_pending_for_extension(db, account_id=ACCOUNT)] == [job_id]
    again = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert (again.op, again.url, again.hint) == ("open_hidden", proxied, "proxy_settle")
    assert active_proxy(db, ACCOUNT).last_check_ok is None

    # 会话活着：跑完之后再取就落到改写过的主机上，照常往下走。
    record_observation(
        db,
        job_id,
        {
            "url": "https://example-com.proxy.library.vanderbilt.edu/article/1",
            "found_pdf_links": ["https://example-com.proxy.library.vanderbilt.edu/1.pdf"],
        },
        account_id=ACCOUNT,
    )
    assert next_command_for_job(db, job_id, account_id=ACCOUNT).op == "fetch"


def test_an_interstitial_that_never_moves_on_ends_as_not_signed_in(
    db, library_id, work_with_doi, blob_store
):
    """次数有上限；用完判这一篇没登录，但证据仍然是弱的，不写全局结论。"""
    job_id, proxied = _on_the_proxy_hop(db, library_id, work_with_doi, blob_store)
    for _ in range(2):
        record_observation(db, job_id, _interstitial(proxied), account_id=ACCOUNT)
        assert next_command_for_job(db, job_id, account_id=ACCOUNT).hint == "proxy_settle"
    record_observation(db, job_id, _interstitial(proxied), account_id=ACCOUNT)

    job = get_job(db, job_id)
    assert (job.status, job.reason) == ("failed", REASON_PROXY_NOT_SIGNED_IN)
    assert active_proxy(db, ACCOUNT).last_check_ok is None


def test_a_real_sign_in_form_on_the_proxy_login_url_is_not_waited_on(
    db, library_id, work_with_doi, blob_store
):
    job_id, proxied = _on_the_proxy_hop(db, library_id, work_with_doi, blob_store)
    record_observation(
        db, job_id, {**_interstitial(proxied), "has_password_field": True}, account_id=ACCOUNT
    )

    job = get_job(db, job_id)
    assert (job.status, job.reason) == ("failed", REASON_PROXY_NOT_SIGNED_IN)
    assert active_proxy(db, ACCOUNT).last_check_ok is None


def test_a_normalised_copy_of_our_own_login_url_is_not_strong_evidence(
    db, library_id, work_with_doi, blob_store
):
    """浏览器升成 https、做了百分号编码，仍然是我们自己要去的那条地址。"""
    job_id, proxied = _on_the_proxy_hop(db, library_id, work_with_doi, blob_store)
    normalised = proxied.replace("http://", "https://", 1).replace("article/1", "article%2F1")
    assert normalised != proxied
    record_observation(db, job_id, _interstitial(normalised), account_id=ACCOUNT)

    assert get_job(db, job_id).reason == REASON_PROXY_SETTLE
    assert active_proxy(db, ACCOUNT).last_check_ok is None


def test_a_pdf_fetched_through_the_proxy_records_the_session_as_alive(
    db, library_id, work_with_doi, blob_store
):
    """★ 强证据（`ok=True`）：经代理真取到了字节 = 这一刻会话是通的。

    有了这一条，**一篇取成就把闸打开了**，用户不必再去设置页点一次「测一下」。
    """
    _set_proxy(db)
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT)
    next_command_for_job(db, job_id, account_id=ACCOUNT)
    record_observation(
        db, job_id,
        {"url": "https://example-com.proxy.library.vanderbilt.edu/article", "found_pdf_links": ["https://example-com.proxy.library.vanderbilt.edu/article.pdf"]},
        account_id=ACCOUNT,
    )

    assert record_upload(
        db, job_id, PDF_BYTES, "through-proxy.pdf", blob_store, account_id=ACCOUNT
    ) is not None

    status = proxy_test_status(db, ACCOUNT)
    assert status.ok is True
    # ~~"写观察步看到的那个主机"~~ → **写取件实际走的那条代理路的主机**。
    # 原来这里断言 `example-com.proxy.…`，那是这个 fixture 恰好在套代理**之后**
    # 又观察了一次才成立的；观察步排在套代理之前时它会写出一个不在代理域的主机
    # （见下面那条判别测试）。判据改成「落地主机在代理域上」——这才是这一栏要
    # 回答的事，两个方向（ok=True / ok=False）也才对称。
    assert status.landed_host == "proxy.library.vanderbilt.edu"


def test_the_landed_host_is_never_the_hop_before_the_proxy(
    db, library_id, work_with_doi, blob_store
):
    """★ 判别：观察步**排在套代理之前**时，别把直取那一跳的主机写成「代理通了」。

    2026-11-03 实跑撞到的（work 1215，Wiley）：trace 是
    `resolving / resolving / observation / proxy_tried`——一条 job 可以在**换到代理
    之前**就观察过一次，之后那一跳取到字节却没有再观察（代理地址在 trace 里是脱敏
    存的，根本不可能以观察步的形式留下来）。于是"最近一次观察"是
    `alz-journals.onlinelibrary.wiley.com`，一个**不在代理域**的主机。

    为什么这是病而不是小瑕疵：同一栏在 `ok=False` 方向表示的恰恰是"落地主机**不在**
    代理域所以判死"。一栏两个相反的意思，就是总原则说的那种病。

    上面那条测试量不到这个——它的 fixture 在套代理之后又观察了一次。
    """
    _set_proxy(db)
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT)
    next_command_for_job(db, job_id, account_id=ACCOUNT)  # ← 这一跳换到代理
    # ★ 刻意不再观察：这就是实跑那条 trace 的形状。

    assert record_upload(
        db, job_id, PDF_BYTES, "through-proxy.pdf", blob_store, account_id=ACCOUNT
    ) is not None

    status = proxy_test_status(db, ACCOUNT)
    assert status.ok is True
    assert status.landed_host.endswith("proxy.library.vanderbilt.edu"), (
        f"「通」旁边写了个不在代理域的主机：{status.landed_host!r}"
    )
    assert "example.com" not in status.landed_host, (
        "写的是套代理**之前**那一跳的主机"
    )


def test_an_extension_fetch_that_never_touched_the_proxy_says_nothing_either(
    db, library_id, work_with_doi, blob_store
):
    """★ 完成标准 2 的另一半：**扩展取到了字节，但这条 job 压根没换到代理那条路。**

    那只说明出版商放用户自己的浏览器进去了（这篇是 OA，或者用户有个人账号），
    和机构代理会话死活无关。写成「代理通了」，就会让一批 OA 文章把一个已经死掉的
    会话刷成活的——和 `..._a_direct_fetch_...` 同一个病，只是从另一条取件路进来。

    2026-11-03 补的：变异探针把 `if _went_through_proxy(trace)` 改成 `if True` 之后
    **全套 76 条测试一条都没失败**，说明这个方向上原来没有判据。
    """
    _set_proxy(db)
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT)
    # ★ 刻意不调 `next_command_for_job`：不调它就不会落 proxy_tried 那一步。
    trace = find_trace_for_job(db, job_id)
    assert not any(step.step_type == "proxy_tried" for step in trace.steps), (
        "前提：这条 job 必须没走过代理"
    )

    assert record_upload(
        db, job_id, PDF_BYTES, "own-login.pdf", blob_store, account_id=ACCOUNT
    ) is not None

    assert proxy_test_status(db, ACCOUNT).tested_at == "", (
        "没走代理的那次取件，不该对代理会话下任何结论"
    )


def test_a_direct_fetch_says_nothing_about_the_proxy_session(
    db, library_id, work_with_doi, blob_store
):
    """★★ 看着像证据其实不是：**服务端直取成功，和代理会话死活无关。**

    `initiate_fulltext_download` 里那条路走的是 `_direct_fetch_pdf`——无身份直取，
    一个 cookie 都不带、压根没经过代理。取到了只说明这篇是 OA。
    把它也写成「代理通了」，会让一批 OA 文章把一个已经死掉的会话刷成活的，
    于是闸永远打不开也永远关不上。
    """
    _set_proxy(db)
    outcome = initiate_fulltext_download(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_with_doi,
        blob_store=blob_store, transport=_transport(),
    )
    assert outcome.status == "succeeded", "前提：这一篇得真的直取成功了"
    assert proxy_test_status(db, ACCOUNT).tested_at == "", "直取成功不是代理的证据"


def test_without_a_proxy_and_without_a_login_prompt_it_just_says_not_found(
    db, library_id, work_with_doi, blob_store
):
    """没配代理、页面上也没有任何登录入口 → 直接失败成"没找到可下载的 PDF"。

    不要让任务停在 `auth_required` 上等一个永远不会有用的点击。
    """
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT)

    job = get_job(db, job_id)
    assert (job.status, job.reason) == ("failed", REASON_PDF_NOT_FOUND)
    assert list_pending_for_extension(db, account_id=ACCOUNT) == ()


def test_no_access_is_a_different_answer_from_please_log_in(
    db, library_id, work_with_doi, blob_store
):
    """出版商写明"没有访问权限" → 终态 `access_restricted`，**不是**"去登录"。

    实测 work 45（Science，DOI 10.1126/science.aen0168）逼出来的：机构代理已经登录
    并且落地在代理域下，但 `/doi/pdf/` 和 `/doi/pdfdirect/` 互相指、两边都是 200 的
    付费墙 HTML。两条病：

      1. 候选来回弹，服务端看到"有候选"就对同一个必然成环的地址 fetch 三次，最后
         给出 `fetch_exhausted`——"连试了几次都没取到字节"，听起来像网络抽风，
         其实是机构订阅不覆盖这篇。扩展那边现在会把走过的地址从候选里剔掉
         （见 background.js 里 found_pdf_links 的契约那段）。
      2. 判定里没有"没权限"这个结论，只有"要登录"。而这两件事该做的事完全相反：
         要登录 → 去设置页登一次，所有文章都通；没权限 → 这一篇就是拿不到，
         指他去登录只会让他白跑。Paperpile 分成 ACCESS_RESTRICTED / LOGIN_REQUIRED
         两个 error，词表也是按出版商分的（extension/publisher_rules.js）。
    """
    _set_proxy(db)
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT)
    next_command_for_job(db, job_id, account_id=ACCOUNT)  # 换代理再开一次

    # 代理这边是通的（落地就在代理域下），页面上写着没权限，而且候选已经被扩展
    # 剔空了——这条链走到头了。
    record_observation(
        db,
        job_id,
        {
            "url": "https://www-science-org.proxy.library.vanderbilt.edu/doi/pdf/10.1126/x",
            "has_paywall": True,
            "found_pdf_links": [],
        },
        account_id=ACCOUNT,
    )
    job = get_job(db, job_id)
    assert (job.status, job.reason) == ("failed", REASON_ACCESS_RESTRICTED)
    assert list_pending_for_extension(db, account_id=ACCOUNT) == ()

    state = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])[work_with_doi]
    assert state.label == (
        "没有访问权限——机构订阅大概不覆盖这篇"
        "（卡在 www-science-org.proxy.library.vanderbilt.edu/doi/pdf/10.1126/x）"
    )
    # **不是 proxy**：卡片上不该画"去设置页登录"的链接，登了也没用。
    assert state.kind != "proxy"
    assert state.needs_human is False


def test_a_login_wall_without_a_proxy_tells_you_to_configure_one(
    db, library_id, work_with_doi, blob_store
):
    """页面要登录、但设置里压根没配代理 → 终态失败，文案是"去配一个"。

    不要停在"等用户点一下"上：没有代理的话，点什么都不会有进展。
    """
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id

    record_observation(
        db, job_id, {"url": ARTICLE_URL, "has_auth_prompt": True}, account_id=ACCOUNT
    )
    job = get_job(db, job_id)
    assert (job.status, job.reason) == ("failed", REASON_NO_PROXY_CONFIGURED)
    assert list_pending_for_extension(db, account_id=ACCOUNT) == ()

    state = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])[work_with_doi]
    assert (state.kind, state.label) == ("proxy", "要机构权限，还没配代理（卡在 example.com/article/1）")


def test_proxy_test_runs_in_the_users_browser_and_records_the_verdict(db):
    """设置页那个「测一下」：开一条任务交给扩展，结果存下来给设置页显示。

    为什么必须经过扩展：代理会话（EZproxy 的 cookie）在**用户浏览器的 profile**
    里，服务端一个字节都没有，自己去连只会看到登录页。Paperpile 的 `Test proxy`
    同样是在扩展里发这一下。
    """
    assert proxy_test_status(db, ACCOUNT).label == "还没配代理"
    assert "先把图书馆给的那条地址存上" in start_proxy_test(db, account_id=ACCOUNT)

    _set_proxy(db)
    assert proxy_test_status(db, ACCOUNT).label == "还没测过"
    assert "开始测了" in start_proxy_test(db, account_id=ACCOUNT)
    # 连点两下不会开出两条任务来。
    assert "已经在测了" in start_proxy_test(db, account_id=ACCOUNT)

    pending = list_pending_for_extension(db, account_id=ACCOUNT)
    assert len(pending) == 1
    assert pending[0].reason == REASON_PROXY_PROBE
    assert pending[0].work_id == 0  # 它不属于任何一篇文献
    job_id = pending[0].job_id
    assert proxy_test_status(db, ACCOUNT).label == "正在测…"

    command = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert command.op == "open_hidden"
    assert command.url.startswith(VU_PROXY.split("$@")[0])

    # 落地还在探针站点上 = 代理会话还活着。
    record_observation(
        db, job_id,
        {"url": "https://onlinelibrary-wiley-com.proxy.library.vanderbilt.edu/"},
        account_id=ACCOUNT,
    )
    job = get_job(db, job_id)
    assert (job.status, job.reason) == ("succeeded", REASON_PROXY_OK)
    status = proxy_test_status(db, ACCOUNT)
    assert (status.ok, status.running) == (True, False)
    # 结论后面必须带时间：代理会话随时会过期，"通了"本身不说明此刻通不通。
    assert status.label.startswith("上次测试：通了（")
    assert "前）" in status.label or "刚刚）" in status.label

    # 再测一次，这回被踢到学校的登录页。
    start_proxy_test(db, account_id=ACCOUNT)
    job_id = list_pending_for_extension(db, account_id=ACCOUNT)[0].job_id
    next_command_for_job(db, job_id, account_id=ACCOUNT)
    record_observation(
        db, job_id, {"url": "https://onevu.vanderbilt.edu/app/x/sso/saml"}, account_id=ACCOUNT
    )
    assert get_job(db, job_id).status == "failed"
    status = proxy_test_status(db, ACCOUNT)
    assert status.ok is False
    assert status.label.startswith("上次测试：没登录（")
    assert "onevu" in status.landed_host
    assert "onevu" in status.label  # 失败时把落地主机也写进去，最说明问题


def test_proxy_login_opens_a_real_tab_that_the_job_lifecycle_owns(db):
    """设置页「去登录」：和「测一下」共用同一条命令循环、同一张判通没通的表，
    分叉在 `open_visible` 这一步，以及开完之后转去 `AWAITING` 悄悄复查。

    以前「去登录」是模板里一个裸 `<a target=_blank>`：点开的标签页不归任何
    job 管，登完也没人关（用户原话："这个认证的sso...没有关闭"）。这条测试
    钉住它现在走的是 job——标签页的开/关交给 `openTab`/`closeTab` 按 job_id
    收，和单篇文章卡片「去解决」同一套生命周期，不是本测试自己要操心的
    另一套机制。
    """
    assert "先把图书馆给的那条地址存上" in start_proxy_login(db, account_id=ACCOUNT)

    _set_proxy(db)
    assert "标签页马上会弹出来" in start_proxy_login(db, account_id=ACCOUNT)
    # 连点两下不会开出两条任务来——和「测一下」同一条纪律，各自只管自己的 reason。
    assert "已经开着一个标签页在等你登录了" in start_proxy_login(db, account_id=ACCOUNT)
    assert proxy_login_running(db, ACCOUNT) is True

    pending = list_pending_for_extension(db, account_id=ACCOUNT)
    assert len(pending) == 1
    assert pending[0].reason == REASON_PROXY_LOGIN
    job_id = pending[0].job_id

    # ★ 第一轮：真标签页，不是隐形的——这是和「测一下」的分叉点。
    first = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert first.op == "open_visible"
    assert first.url.startswith(VU_PROXY.split("$@")[0])
    assert get_job(db, job_id).reason == REASON_PROXY_LOGIN_AWAITING
    # ★ 带上 watch_pattern：扩展订阅这个标签页的 onUpdated，URL 一旦命中这段
    #   子串就立刻复查+收尾，不必等下一轮轮询闹钟（refs/extension-event-driven
    #   -watch.md）。和 `_finish_proxy_test` 判断"通没通"用的必须是同一个判据，
    #   否则会出现"扩展说通了、服务端复查说没通"的自相矛盾。
    assert first.watch_pattern == PROXY_PROBE_HOST_PATTERN

    # ★★ 第二轮（人还在标签页上打密码/MFA，什么都没发生）：**必须不是**
    #   `open_visible` 第二次。第一版的 bug 正是这里——没切 reason，于是扩展
    #   每轮醒来都重新 `openTab`，而 `openTab` 对已经开着的标签页做的事是
    #   "抢焦点"：用户正在填密码，隔几秒被抢一次窗口焦点，而且这条命令从不
    #   调 `/observe`，所以服务端永远不知道人登完了没有——5 分钟一到直接判
    #   超时，不管登没登成。
    second = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert second.op == "wait"
    # hint 故意**不是** `"awaiting_resume"`——那个值是背景 JS 认得的"去后台
    # 重爬一遍"信号，`AWAITING` 这一档现在完全靠标签页事件驱动（`watch_pattern`
    # 命中就直接 `POST /observe`，见 extension/background.js 的 `onUpdated`
    # 监听器），闹钟轮询到这条 job 时不该再悄悄敲一次出版商。
    assert second.hint == ""
    assert proxy_login_running(db, ACCOUNT) is True  # 还在等，按钮不该放行重开一条

    # 登完了，落在探针站点上——和「测一下」走的是同一张判断表
    # （`_finish_proxy_test`），所以 `proxy_test_status` 也会跟着更新。这次
    # 调用模拟的正是扩展 `onUpdated` 监听器命中 `watch_pattern` 之后直接上报
    # 的那个最小观察对象（只有 `url`）。
    record_observation(
        db, job_id,
        {"url": "https://onlinelibrary-wiley-com.proxy.library.vanderbilt.edu/"},
        account_id=ACCOUNT,
    )
    job = get_job(db, job_id)
    assert (job.status, job.reason) == ("succeeded", REASON_PROXY_OK)
    assert proxy_login_running(db, ACCOUNT) is False
    assert proxy_test_status(db, ACCOUNT).ok is True


def test_resume_is_only_for_jobs_that_are_waiting_on_a_human(
    db, library_id, work_with_doi, blob_store
):
    """正在跑的任务点不动（用户连点两下、或者两个标签页都开着同一个库）。"""
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id

    assert "正在处理" in request_resume(db, job_id, account_id=ACCOUNT)
    assert get_job(db, job_id).reason == REASON_FETCHING  # 没被改掉

    with pytest.raises(ValueError):
        request_resume(db, job_id, account_id=ACCOUNT + 1)


def test_card_states_tell_the_page_what_button_to_draw(
    db, library_id, work_with_doi, blob_store
):
    """卡片要画「去解决」还是「正在取…」，由这个函数回答。"""
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id

    states = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])
    assert states[work_with_doi].kind == "working"
    assert states[work_with_doi].needs_human is False

    record_observation(
        db, job_id, {"url": CAPTCHA_URL, "has_captcha": True}, account_id=ACCOUNT
    )
    states = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])
    assert (states[work_with_doi].kind, states[work_with_doi].job_id) == ("captcha", job_id)
    assert states[work_with_doi].needs_human is True

    # 卡片上显示的是**具体到步**的话，不是三选一的笼统状态——用户看不出"正在取…"
    # 到底走到哪一步、错在哪，是这一版要解决的问题。
    assert states[work_with_doi].label == "需要人机验证"
    # ★ 它**不是** `running` 了（2026-10-30 加 `blocked`）：等人点按钮的任务有
    #   自己的状态。但它仍然是一条**没结束**的任务，所以那道「这篇已经在取了」的
    #   闸照旧挡得住——这才是 `is_in_flight` 要回答的问题。
    assert states[work_with_doi].status == "blocked"
    assert states[work_with_doi].is_in_flight is True

    # 别人的库、以及没在跑的文献，都不该出现在这里。
    assert latest_states_for_works(db, account_id=ACCOUNT + 1, work_ids=[work_with_doi]) == {}
    assert latest_states_for_works(db, account_id=ACCOUNT, work_ids=[]) == {}


def test_is_settling_only_true_while_the_machine_is_actively_working():
    """`is_settling` 决定页面要不要把指纹顶变、好盯着这一步落定。

    病根（2026-11-08 用户撞上）：两篇同时停在 `fetching`，卡片指纹只看 status/reason
    就连 3 轮不变 → 调度器误判"卡住了"把轮询停掉 → job 之后转 `failed`，卡片永远停在
    「扩展正在打开文章页…」。修法是「还有一篇在 settling 就把指纹顶变一轮」，所以这个
    谓词的边界必须对：

      - `running` + 真在动的那几步（resolving/fetching/proxy_probe…）→ True，要盯。
      - `running` + `awaiting_extension` → **False**：在等浏览器来接、可能停好几天，
        盯着就等于无限轮询（这正是它和 `is_in_flight` 的分界：in_flight 把它算进去）。
      - `blocked`（等人点按钮）/ 终态 failed、succeeded → False：都不是"机器此刻在动"。
    """
    def state(status: str, reason: str) -> FulltextWorkState:
        return FulltextWorkState(work_id=1, job_id=1, reason=reason, status=status)

    for reason in (REASON_FETCHING, REASON_PROXY_PROBE, REASON_PDF_FOUND, REASON_RECHECK, ""):
        assert state("running", reason).is_settling is True, reason

    # 等浏览器来接：running，但会停好几天，不盯——和 is_in_flight 的分界就在这一行。
    parked = state("running", "awaiting_extension")
    assert (parked.is_in_flight, parked.is_settling) == (True, False)

    # 等人点按钮（blocked 不是 running）、以及各种终态：都不盯。
    assert state("blocked", REASON_CAPTCHA_REQUIRED).is_settling is False
    assert state("failed", REASON_PROXY_NOT_SIGNED_IN).is_settling is False
    assert state("succeeded", "stored").is_settling is False


def test_waiting_on_a_human_eventually_gives_up(db, library_id, work_with_doi, blob_store):
    """人点过按钮之后，后台复查不能无限打转。

    实测过的结局（job 154）：人点过 Cloudflare 了，文章页 200，但 PDF 那个地址
    **自己又一道挑战**一直 403——任务就永远停在 `awaiting_resume`，每 15 秒敲一次
    出版商的 403，不会结束；而卡片上一直写着"等你在那一页上弄完…"，从外面完全
    看不出它已经没救了。

    复查前的那次观察（把任务推进 `captcha_required` 的那一次）**不算进额度**：
    额度是从"把那一页开给人"那一刻起算的。
    """
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(
        db, job_id, {"url": CAPTCHA_URL, "has_captcha": True}, account_id=ACCOUNT
    )
    request_resume(db, job_id, account_id=ACCOUNT)
    next_command_for_job(db, job_id, account_id=ACCOUNT)  # open_visible，打下记号
    assert get_job(db, job_id).reason == REASON_AWAITING_RESUME

    blocked = {"url": CAPTCHA_URL, "has_captcha": True}
    for _ in range(MAX_RESUME_RECHECKS - 1):
        record_observation(db, job_id, dict(blocked), account_id=ACCOUNT)
    job = get_job(db, job_id)
    assert (job.status, job.reason) == ("running", REASON_AWAITING_RESUME)

    record_observation(db, job_id, dict(blocked), account_id=ACCOUNT)
    job = get_job(db, job_id)
    assert (job.status, job.reason) == ("failed", REASON_RESUME_TIMED_OUT)

    state = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])[work_with_doi]
    assert state.is_failure is True
    assert state.label == (
        "等太久了，那一页一直没通过——可以再点一次重试（卡在 example.com/cdn-cgi/challenge）"
    )


def test_the_history_lists_every_attempt_including_the_successful_one(
    db, library_id, work_with_doi, blob_store
):
    """单篇视图里的「取件历史」和卡片上那句状态字是两回事。

    卡片要的是"最近一次怎么样"，而且成功的不显示（PDF 按钮就是结果）；历史要的
    是"试过几次、每次什么结果"——"前两次被挡、第三次换代理成了"这条线索只有
    列出来才看得见。
    """
    from domain.jobs import transition

    first = _park(db, library_id, work_with_doi, blob_store).job_id
    transition(db, first, "failed", reason=REASON_FETCH_EXHAUSTED, allowed=FULLTEXT_TRANSITIONS)
    second = _park(db, library_id, work_with_doi, blob_store).job_id
    transition(db, second, "succeeded", reason="stored", allowed=FULLTEXT_TRANSITIONS)

    history = history_for_work(db, account_id=ACCOUNT, work_id=work_with_doi)

    assert [e.job_id for e in history] == [second, first]  # 新的在前
    assert [e.status for e in history] == ["succeeded", "failed"]
    assert history[0].label == "已存下"
    # 同一时刻卡片上什么都不显示：最近一次是成功的
    assert latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi]) == {}


def test_the_history_only_covers_the_work_you_asked_about(db, library_id, work_with_doi, blob_store):
    from domain.works import add_identifier, create_work

    other = create_work(db, library_id=library_id, title="另一篇", year=2024).id
    add_identifier(db, library_id=library_id, work_id=other, scheme="doi", value="10.1234/other")
    _park(db, library_id, work_with_doi, blob_store)
    _park(db, library_id, other, blob_store)

    history = history_for_work(db, account_id=ACCOUNT, work_id=other)

    assert len(history) == 1
    assert history[0].work_id == other


def test_only_a_failed_attempt_gets_a_retry_button_not_a_conclusion(
    db, library_id, work_with_doi, blob_store
):
    """「重试」按钮只给"尝试失败"，不给"结论"。

    `fetch_exhausted`（连试几次都没取到字节）换个时间、换个代理会话可能不一样；
    而 `access_restricted`（机构没订这篇）和 `pdf_not_found`（这个来源页上就是
    没有）再点一次得到的是同一句话——给按钮等于骗人。卡片上那两种只有一句灰字。
    """
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    for reason, retryable in (
        (REASON_FETCH_EXHAUSTED, True),
        (REASON_RESUME_TIMED_OUT, True),
        # 等人超时 / worker 没了：都是"尝试没走完"，再点一次可能不一样 → 给按钮。
        (REASON_WAITED_TOO_LONG, True),
        (REASON_WORKER_LOST, True),
        (REASON_ACCESS_RESTRICTED, False),
        (REASON_PDF_NOT_FOUND, False),
    ):
        assert (reason in RETRYABLE_FAILURE_REASONS) is retryable, reason

    from domain.jobs import transition

    transition(db, job_id, "failed", reason=REASON_FETCH_EXHAUSTED, allowed=FULLTEXT_TRANSITIONS)
    state = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])[work_with_doi]
    assert (state.is_failure, state.can_retry, state.needs_human) == (True, True, False)


def test_an_unfinished_job_does_not_get_a_retry_button(db, library_id, work_with_doi, blob_store):
    """还在跑的时候不给「重试」——那会变成"同一篇开第二条任务"，而
    `initiate_fulltext_download` 本来就会把它跳过（§15.1），按钮点了没反应。
    """
    _park(db, library_id, work_with_doi, blob_store)
    state = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])[work_with_doi]
    # ★ 判据必须和那道闸用**同一个**谓词。加 `blocked` 之前两边都写 `is_running`，
    #   一起错所以看不出来；现在两边都问「非终态」。
    assert state.is_in_flight is True
    assert state.can_retry is False


def test_the_card_says_whether_the_challenge_needs_a_click(
    db, library_id, work_with_doi, blob_store
):
    """扩展自己试过一遍了没过，卡片上要换一句话说。

    非交互式的挑战扩展会先开一个后台标签页自己解（计划 §18.11③）。所以观察里
    带着 `challenge_mode != interactive` 还报上来，意思是**自动过关已经失败**——
    这时候再说"需要人机验证"会让人去页面上找哪里要点，而实际上他只要点
    「去解决」，那一页在真窗口里多半自己就过了。
    """
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(
        db,
        job_id,
        {
            "url": CAPTCHA_URL,
            "has_captcha": True,
            "challenge_type": "Cloudflare",
            "challenge_mode": "non_interactive",
        },
        account_id=ACCOUNT,
    )
    state = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])[work_with_doi]
    assert state.kind == "captcha"  # 按钮还是「去解决」：这是他唯一能做的事
    assert state.label == "Cloudflare 挡住了，自动过关没成功"

    # 要人点的那种：扩展压根没试。**点名是哪一家**（用户 2026-11-06 要的，
    # 原话「做成显示遇到了 cra 挑战」）——原来这一支说那句笼统的"需要人机验证"，
    # 用户看不出挡他的是谁。
    record_observation(
        db,
        job_id,
        {
            "url": CAPTCHA_URL,
            "has_captcha": True,
            "challenge_type": "Cloudflare",
            "challenge_mode": "interactive",
        },
        account_id=ACCOUNT,
    )
    state = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])[work_with_doi]
    assert state.label == "Cloudflare 挡住了，要你自己点一下"

    # 认不出是哪一家就别编一个家名出来。
    record_observation(
        db, job_id, {"url": CAPTCHA_URL, "has_captcha": True}, account_id=ACCOUNT
    )
    state = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])[work_with_doi]
    assert state.label == "需要人机验证"


def test_elsevier_cra_hands_off_to_the_user(db, library_id, work_with_doi, blob_store):
    """Elsevier `ElsevierCra`：和别家交互式验证码一样**交给人**，不再判死。

    病史：2026-11-08 曾认定它"服务端/人都过不去"，一观察到就终态失败、不给
    「去解决」。2026-11-09 用户实测：同一篇的 ElsevierCra，自己在浏览器里点一下
    就过、就看到全文。所以现在它走 `captcha_required`→ blocked →「去解决」→ resume
    （真窗口打开那一页、人点一下、后台拿清关会话重开取 PDF）。
    """
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(
        db,
        job_id,
        {
            "url": CAPTCHA_URL,
            "has_captcha": True,
            "challenge_type": "ElsevierCra",
            "challenge_mode": "interactive",
        },
        account_id=ACCOUNT,
    )
    job = get_job(db, job_id)
    # blocked = 停下来等人点按钮，不是终态失败
    assert (job.status, job.reason) == ("blocked", REASON_CAPTCHA_REQUIRED)

    state = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])[work_with_doi]
    assert state.needs_human is True   # 卡片上出「去解决」按钮
    assert state.kind == "captcha"
    assert state.can_retry is False    # 不是失败，给的是「去解决」不是「重试」
    assert state.label == "ElsevierCra 挡住了，要你自己点一下"


def test_failure_label_shows_where_it_got_stuck(db, library_id, work_with_doi, blob_store):
    """终态失败的那句话要带上**卡在哪个页面**，不能是一句干巴巴的结论。

    用户原话："直接提示没有访问权限了,中间啥都不出了么,也不知道你进到哪一步咋样
    了"——`access_restricted` 这种固定文案只说得出"结论"，说不出"证据"，没法帮
    用户自己判断是不是真的该找图书馆员要权限，还是另有蹊跷（比如这次其实是代理
    没生效，落回了裸的出版商地址）。query 里的一次性 token 已经被 `caps/redact`
    脱敏过，所以这里给的 host+path 不会泄漏任何敏感信息。
    """
    _set_proxy(db)
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT)
    next_command_for_job(db, job_id, account_id=ACCOUNT)  # 换代理再开一次

    # 代理没有把地址换成图书馆域名——落回了裸的出版商主机，这正是用户这次撞上的
    # 那种"看起来像没权限，其实代理没生效"的情况。
    record_observation(
        db,
        job_id,
        {
            "url": "https://www.sciencedirect.com/science/article/pii/x?token=abc",
            "has_paywall": True,
            "has_auth_prompt": True,
        },
        account_id=ACCOUNT,
    )
    job = get_job(db, job_id)
    assert (job.status, job.reason) == ("failed", REASON_ACCESS_RESTRICTED)

    state = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])[work_with_doi]
    assert state.label == (
        "没有访问权限——机构订阅大概不覆盖这篇"
        "（卡在 www.sciencedirect.com/science/article/pii/x）"
    )
    # 没撞上失败之前（还在跑的时候）不该带这截诊断信息——那是给"已经死透了、
    # 页面也被关掉了"的情况留的最后一点线索，不是常态噪音。
    running_job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, running_job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT)
    running_state = latest_states_for_works(
        db, account_id=ACCOUNT, work_ids=[work_with_doi]
    )[work_with_doi]
    assert "卡在" not in running_state.label


def test_a_failed_job_still_shows_up_on_the_card(db, library_id, work_with_doi, blob_store):
    """失败的那次必须在卡片上留一句话。

    原来只扫 running 的 job，于是 `fetch_exhausted` 这种结局除了页面顶部一闪而过
    的横幅之外**什么都不剩**——用户再回到列表页只会看到一个干干净净的 Add PDF，
    完全不知道刚才那次为什么没成。成功的那次反过来不用显示：卡片上多出来的那个
    PDF 按钮就是结果。
    """
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    cancel_fulltext_job(db, job_id, account_id=ACCOUNT)

    state = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])[work_with_doi]
    assert (state.is_in_flight, state.is_failure, state.needs_human) == (False, True, False)
    assert state.label == "已取消"


def test_a_failed_card_clears_after_its_ttl(db, library_id, work_with_doi, blob_store):
    """失败只在卡片上留一会儿（`FAILED_CARD_TTL_SECONDS`）。

    用户 2026-11-09：「之前错误的状态无论过多久一直显示在那儿，这也有问题；失败状态
    差不多显示 1 分钟就回到空状态，大不了再跑一遍。」刚失败的还要在（用户点完得看到
    为什么没成），过了 TTL 就当它不存在、这一篇不再返回（卡片回到空白 Add PDF）。
    """
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    cancel_fulltext_job(db, job_id, account_id=ACCOUNT)

    # 刚失败：还在卡片上
    fresh = latest_states_for_works(db, account_id=ACCOUNT, work_ids=[work_with_doi])
    assert work_with_doi in fresh and fresh[work_with_doi].is_failure

    # 把"现在"推到 TTL 之后 → 这一篇不再返回（注入 now，house style）
    later = datetime.now(UTC) + timedelta(seconds=FAILED_CARD_TTL_SECONDS + 5)
    assert latest_states_for_works(
        db, account_id=ACCOUNT, work_ids=[work_with_doi], now=later
    ) == {}

    # 边界内（TTL 之前）还在：不是"只要给了 now 就藏"
    still = datetime.now(UTC) + timedelta(seconds=FAILED_CARD_TTL_SECONDS - 5)
    assert work_with_doi in latest_states_for_works(
        db, account_id=ACCOUNT, work_ids=[work_with_doi], now=still
    )


def test_commands_and_observations_are_account_scoped(db, library_id, work_with_doi, blob_store):
    """带着一个有效 token 也不能对别人的 job 动手。"""
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id

    assert next_command_for_job(db, job_id, account_id=ACCOUNT + 1).op == "fail"
    with pytest.raises(ValueError):
        record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=ACCOUNT + 1)
    with pytest.raises(ValueError):
        cancel_fulltext_job(db, job_id, account_id=ACCOUNT + 1)


def test_a_truly_nonexistent_job_id_looks_exactly_like_someone_elses_job(
    db, library_id, work_with_doi, blob_store
):
    """"查不到"必须只有一种样子——不管是这个 id 压根没发过，还是发过但是
    别人的账号。

    这道闸原来漏了一半：`get_job` 对真不存在的 id 抛 `JobNotFound`，而「存在
    但不是你的」走的是另一条路（`next_command_for_job` 正常 200 返回
    `Command(op="fail")`；`record_observation`/`cancel_fulltext_job` 走
    `_require_owned` 抛 `ValueError`）。`JobNotFound` 原来没被接住，会一路
    穿到路由层变成不同的响应形状——持有一个有效 token 的人，靠这个形状差异
    就能二分出哪些 job id 真的存在，而这正是「报'不存在'而不是'不是你的'」
    这条规则本来要挡住的事。
    """
    owned_job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    nonexistent_job_id = owned_job_id + 10_000  # 这个库里从没发过的 id

    # next_command_for_job：两种"查不到"必须是同一个 Command 形状。
    assert (
        next_command_for_job(db, nonexistent_job_id, account_id=ACCOUNT).op
        == next_command_for_job(db, owned_job_id, account_id=ACCOUNT + 1).op
        == "fail"
    )

    # record_observation / cancel_fulltext_job：两种"查不到"必须是同一种异常。
    for job_id in (nonexistent_job_id, owned_job_id):
        account = ACCOUNT if job_id == nonexistent_job_id else ACCOUNT + 1
        with pytest.raises(ValueError):
            record_observation(db, job_id, {"url": ARTICLE_URL}, account_id=account)
        with pytest.raises(ValueError):
            cancel_fulltext_job(db, job_id, account_id=account)


def test_upload_from_extension_finishes_a_parked_job(db, library_id, work_with_doi, blob_store):
    """扩展把字节传回来，这条停着的 job 才算走完：附件挂上、job succeeded。"""
    from domain.attachments import list_attachments_for_work

    job_id = _park(db, library_id, work_with_doi, blob_store).job_id

    record_upload(db, job_id, PDF_BYTES, "from-extension.pdf", blob_store, account_id=ACCOUNT)

    assert get_job(db, job_id).status == "succeeded"
    assert [a.filename for a in list_attachments_for_work(db, work_with_doi)] == [
        "from-extension.pdf"
    ]


def test_cancel_marks_the_job_cancelled(db, library_id, work_with_doi, blob_store):
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id

    cancel_fulltext_job(db, job_id, account_id=ACCOUNT)

    assert get_job(db, job_id).status == "cancelled"
    assert list_pending_for_extension(db, account_id=ACCOUNT) == ()


def test_fetch_is_capped_so_the_loop_cannot_spin_forever(
    db, library_id, work_with_doi, blob_store
):
    """取不到字节时扩展会重新观察 → 又回到 pdf_found。两边各自都"对"，
    合起来是个死循环：每轮开一个新标签页、消耗一次出版商的一次性 token。
    封顶之后第 N+1 次直接判失败，告诉用户，别空转（实测踩到过）。
    """
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(
        db, job_id, {"url": ARTICLE_URL, "found_pdf_links": [PDF_URL]}, account_id=ACCOUNT
    )

    for _ in range(3):
        assert next_command_for_job(db, job_id, account_id=ACCOUNT).op == "fetch"
        # 扩展取不到，于是重新观察，服务端又判回 pdf_found——就是那个循环。
        record_observation(
            db, job_id, {"url": ARTICLE_URL, "found_pdf_links": [PDF_URL]}, account_id=ACCOUNT
        )

    stopped = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert (stopped.op, stopped.reason) == ("fail", REASON_FETCH_EXHAUSTED)
    assert get_job(db, job_id).status == "failed"
    assert list_pending_for_extension(db, account_id=ACCOUNT) == ()


def test_a_page_the_user_is_still_working_on_does_not_count_as_resolved(
    db, library_id, work_with_doi, blob_store
):
    """用户还停在挡路的那一页上时，**不许判成"他弄完了"**。

    实测踩过（2026-10-13，当时是机构登录页）：那一眼是"没有验证码、但要登录"，
    原来这里只问"还是不是验证码"，于是判成解完 → `recheck` → 下发
    `open_hidden(hint="fresh")` → 扩展按约定 `closeTab`，**把用户正在操作的那个
    标签页关掉**。用户看到的就是"页面自己关了、退回去了"。

    SSO 那条路已经从流程里摘掉了（见
    `test_proxy_that_bounces_us_to_sso_is_a_dead_end_not_a_waiting_room`），但这条
    规矩对人机验证这条路照样成立：解完验证码常常会落到一个要登录的中转页上。
    """
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id

    record_observation(db, job_id, {"url": CAPTCHA_URL, "has_captcha": True}, account_id=ACCOUNT)
    assert get_job(db, job_id).reason == REASON_CAPTCHA_REQUIRED

    request_resume(db, job_id, account_id=ACCOUNT)
    assert next_command_for_job(db, job_id, account_id=ACCOUNT).op == "open_visible"
    assert get_job(db, job_id).reason == REASON_AWAITING_RESUME

    # ★ 验证码过了，但落到一个要登录的中转页——**挡路的还在**，状态不许动，
    # 扩展也不许收到"重开"的命令（那会把他正在看的那页关掉）。
    record_observation(
        db, job_id,
        {"url": CAPTCHA_URL, "title": "Sign In", "has_auth_prompt": True},
        account_id=ACCOUNT,
    )
    assert get_job(db, job_id).reason == REASON_AWAITING_RESUME
    assert next_command_for_job(db, job_id, account_id=ACCOUNT).op == "wait"

    # 真的干净了（既没验证码也没登录入口，而且找到了 PDF）→ 这才算弄完，
    # 从头再走一遍：带着刚拿到的 cookie 重开文章页。
    record_observation(
        db, job_id,
        {"url": ARTICLE_URL, "title": "文章", "found_pdf_links": [PDF_URL]},
        account_id=ACCOUNT,
    )
    assert get_job(db, job_id).reason == REASON_RECHECK
    reopen = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert (reopen.op, reopen.hint) == ("open_hidden", "fresh")


def test_once_on_the_proxy_path_every_retry_stays_on_the_proxy_path(
    db, library_id, work_with_doi, blob_store
):
    """换过代理之后，`recheck` 的重爬也要走代理地址，不能退回直取。

    退回去的后果（实测）：直取那条路本来就是被 Cloudflare 403 挡住才换的代理，
    人弄完了再去敲它，只会又判成"需要人机验证"，把用户绕回原地。
    """
    _set_proxy(db)
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id

    record_observation(db, job_id, {"url": ARTICLE_URL, "has_captcha": True}, account_id=ACCOUNT)
    proxied = next_command_for_job(db, job_id, account_id=ACCOUNT).url
    record_observation(db, job_id, {"url": proxied, "has_captcha": True}, account_id=ACCOUNT)
    assert get_job(db, job_id).reason == REASON_CAPTCHA_REQUIRED

    request_resume(db, job_id, account_id=ACCOUNT)
    assert next_command_for_job(db, job_id, account_id=ACCOUNT).op == "open_visible"
    # 解完了（这一眼干干净净：既没验证码也没 PDF 链接）
    record_observation(db, job_id, {"url": proxied, "title": "文章页"}, account_id=ACCOUNT)
    assert get_job(db, job_id).reason == REASON_RECHECK

    reopen = next_command_for_job(db, job_id, account_id=ACCOUNT)
    assert (reopen.op, reopen.hint, reopen.url) == ("open_hidden", "fresh", proxied)


# ── 落盘之后改名归 app 层（2026-10-27）───────────────────────────────────
#
# 本模块**不认识命名模板**：读它就得 import `features/uploading`，而 features
# 之间零互依赖（lint 规则 4 会抓，2026-10-27 实测抓住过）。按模板改名是
# **后置**的一步，由 app 层拿着下面这些 id 去调——见 `app/shell/naming.py`。
# 所以这里钉的是「我把 id 交出来了」，模板那件事在 app 层的测试里钉。


def test_a_fetched_pdf_keeps_this_modules_own_default_name(db, library_id, blob_store):
    """★ 这条拦的是"顺手让 fulltext 认识命名模板"。它只该用自己的默认名。"""
    from domain.attachments import list_attachments_for_work
    from domain.works import add_identifier, create_work

    work = create_work(db, library_id=library_id, title="默认名", year=2020)
    add_identifier(db, library_id=library_id, work_id=work.id, scheme="doi", value="10.1/abc")

    initiate_fulltext_download(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work.id,
        blob_store=blob_store, source_url=ARTICLE_URL, transport=_transport(),
    )

    attachment = list_attachments_for_work(db, work.id)[0]
    assert attachment.filename == "2020-默认名.pdf"
    #: 没人改过名，所以"现在叫什么"和"进来时叫什么"是同一个答案。
    assert attachment.original_filename == attachment.filename


def test_the_extension_upload_hands_back_the_attachment_id(
    db, library_id, work_with_doi, blob_store
):
    """★ 不交出 id 的话 app 层**没有东西可以拿去改名**，而那条路会静悄悄地
    什么都不做——没有任何一步会报错。"""
    from domain.attachments import list_attachments_for_work

    job_id = _park(db, library_id, work_with_doi, blob_store).job_id

    attachment_id = record_upload(
        db, job_id, PDF_BYTES, "from-extension.pdf", blob_store, account_id=ACCOUNT
    )

    assert attachment_id is not None
    assert [a.id for a in list_attachments_for_work(db, work_with_doi)] == [attachment_id]


def test_a_work_blocked_on_a_captcha_cannot_start_a_second_job(
    db, library_id, work_with_doi, blob_store
):
    """★★ 一篇卡在验证码上的文献，再点一次「取全文」不许开第二条任务。

    这是 `blocked` 这个状态最贵的那个后果。那道闸（`initiate_fulltext_download`
    开头）问的是「这篇还有没有一条没结束的取件任务」，2026-10-30 之前它写的是
    `is_running`（`status == "running"`）。加 `blocked` 之后等人的那条不再是
    `running`，老写法会**放行**：

      同一篇并行两条取件任务 → 堆出两个一模一样的标签页 → 两条都跑完会挂两份
      字节完全相同的附件，并把先前那条 `main` 降级成 `other`
      （attachment 8/9 就是这么来的那个老 bug）。

    ★ 为什么不能靠 `test_an_unfinished_job_does_not_get_a_retry_button` 代劳：
      那条用的是 `_park` 出来的 job，reason 是 `fetching`、status 还是
      `running`，**压根走不到 blocked**。把 `is_in_flight` 换回
      `status == "running"` 它照样全绿（实测，2026-10-30 的变异检查）。
      判据要跟着它量得到的那一层走。
    """
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(
        db, job_id, {"url": CAPTCHA_URL, "has_captcha": True}, account_id=ACCOUNT
    )
    assert get_job(db, job_id).status == "blocked", "前提：它得真停在等人上"

    again = initiate_fulltext_download(
        db,
        account_id=ACCOUNT,
        library_id=library_id,
        work_id=work_with_doi,
        blob_store=blob_store,
        source_url=ARTICLE_URL,
        transport=_transport(article=BARE_HTML),
    )
    assert again.status == "skipped"
    assert again.job_id == job_id, "要把用户指回同一张卡片上那条，不是新开一条"


# ── ②.b：交出去的那一刻说出最多等多久（2026-10-30）────────────────────────


def test_parking_says_how_long_it_will_wait_for_the_extension(
    db, library_id, work_with_doi, blob_store
):
    """★ 直取撞墙、交给扩展之后，这条 job 必须带一个截止时间。

    不带的话它永久挂在 `running` 上：没装扩展（或者扩展没开）的账号上压根不会有
    人来接。这是 §79.1 那 40 条 `proxy_test` 的同一个洞，只是入口不同。
    """
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    job = get_job(db, job_id)
    assert job.status == "running"
    assert job.leased_until is not None, "交给扩展了却没说最多等多久"
    waited = (job.leased_until - job.created_at).total_seconds()
    assert waited == pytest.approx(PATIENCE_FOR_EXTENSION_SECONDS, abs=60)


def test_a_proxy_test_says_how_long_it_will_wait_for_the_extension(db):
    """★ 同一条规则，在「测一下代理」那条路上。

    那 40 条停了 10 天的 job 就是从这里漏出去的：`smoke_settings.py` 建的一次性
    账号上没有扩展，而这条 job 当初没有耐心（§79.1）。
    """
    _set_proxy(db)
    assert "开始测了" in start_proxy_test(db, account_id=ACCOUNT)
    jobs = list_jobs(db, account_id=ACCOUNT, kind=JOB_KIND_PROXY_TEST)
    assert len(jobs) == 1
    assert jobs[0].leased_until is not None, "交给扩展了却没说最多等多久"


def test_the_patience_for_the_extension_outlasts_a_legitimate_session(db):
    """★★ 判据：给扩展的耐心必须**明显长于**一次合法会话，否则是误杀。

    这一层**刻意不在每次下发命令时刷新租约**（少一个机制）。代价是上限必须一次
    性留足。算一遍：扩展 30 秒轮一次（`extension/background.js` 的
    `POLL_PERIOD_MINUTES = 0.5`），等人那段最多复查 `MAX_RESUME_RECHECKS` 次。

    ★ 这条测试守的是**那个取舍**，不是某个具体数字。谁要把耐心调小，先在这里
      说明新的上限为什么还够；或者就把"每次下发命令都刷新"做出来，然后删掉它。
    """
    longest_legitimate_session = MAX_RESUME_RECHECKS * 30
    assert PATIENCE_FOR_EXTENSION_SECONDS > longest_legitimate_session * 3, (
        f"给扩展 {PATIENCE_FOR_EXTENSION_SECONDS}s，而一次合法会话能有 "
        f"{longest_legitimate_session}s——余量不到 3 倍，会把正在干活的 job 扫掉"
    )


def test_a_stuck_proxy_test_stops_blocking_the_button(db):
    """★★ ②.c：一条卡住的代理测试**不许永久按住**设置页那个按钮。

    2026-10-30 之前这道闸问的是 `status == "running"`，而「交给扩展却没人来」正好
    一直是 `running`。于是点「测一下」只会得到「已经在测了，等几秒刷新一下」——
    那个"几秒"实测是 10 天（§79.1 的 40 条）。

    现在它问的是「有没有一条**耐心还没用完**的测试」，判据和
    `expire_overdue_jobs` 用的是同一个 `leased_until`：扫描负责把事实写下来，
    这道闸负责现在就别拦着用户。
    """
    _set_proxy(db)
    assert "开始测了" in start_proxy_test(db, account_id=ACCOUNT)
    assert "已经在测了" in start_proxy_test(db, account_id=ACCOUNT)
    assert proxy_test_status(db, ACCOUNT).running is True

    # 把耐心倒拨到过去，模拟扩展一直没来。
    job = list_jobs(db, account_id=ACCOUNT, kind=JOB_KIND_PROXY_TEST)[0]
    row = db.get(Job, job.id)
    row.leased_until = datetime.now(UTC) - timedelta(minutes=1)
    db.flush()

    assert proxy_test_status(db, ACCOUNT).running is False, "过了耐心就不算还在测"
    assert "开始测了" in start_proxy_test(db, account_id=ACCOUNT), "必须放他重测"
    assert len(list_jobs(db, account_id=ACCOUNT, kind=JOB_KIND_PROXY_TEST)) == 2


def test_waiting_for_a_human_is_five_minutes_not_a_day(db, library_id, work_with_doi, blob_store):
    """★★ 「在等人」只等 5 分钟（用户 2026-11-03 定，原来是 24 小时）。

    原话：「这种每一条 jobs 如果超过一定时间比如 5 分钟，就判失败，取消。后面需要我
    自然会再开 jobs。」

    ★ 判据为什么不是「5 分钟够不够他点一下」，而是**和代理会话寿命比**：
      实测代理会话只活约 1 小时 45 分钟（决策史 §88.1）。等一天的那条 job，用户第二天
      点开的是一个**必然失败**的标签页——队列替他记了一整天，记的还是一件做不成的事。
      **重开一条 job 比维护一个长期待办便宜。** 所以耐心要远短于会话寿命。

    ★ 这条和那句人话是一对：`FULLTEXT_STAGE_LABELS[REASON_WAITED_TOO_LONG]` 里写着
      「等了 5 分钟」。改了数不改话，卡片就会承诺一个它不打算守的等待时间。

    ★ 它**取代**了原来那条 `test_a_captcha_gives_the_user_a_day_to_come_back`
      （断言 `hours >= 12`）。规则被推翻时旧测试必须删掉，不是放着不管——
      两条测试对同一件事给出相反的答案，下一个人改哪条都"有测试支持"。
    """
    from features.fulltext.service import PATIENCE_FOR_HUMAN_SECONDS

    assert PATIENCE_FOR_HUMAN_SECONDS == 5 * 60
    measured_session_life = 105 * 60  # §88.1 实测的 1 小时 45 分钟
    assert PATIENCE_FOR_HUMAN_SECONDS < measured_session_life / 10, (
        "等人的耐心必须远短于代理会话寿命，否则他回来时那一页已经不可能成功了"
    )
    assert "5 分钟" in FULLTEXT_STAGE_LABELS[REASON_WAITED_TOO_LONG], (
        "改了耐心却没改那句人话——卡片会承诺一个它不守的等待时间"
    )

    # 真落到一条 job 上：停进 blocked 的那一刻就得带着这个耐心。
    # （不配代理，撞验证码就直接进 blocked，不走「换代理再试一次」那一跳。）
    job_id = _park(db, library_id, work_with_doi, blob_store).job_id
    record_observation(db, job_id, {"url": CAPTCHA_URL, "has_captcha": True}, account_id=ACCOUNT)
    job = get_job(db, job_id)
    assert job.status == "blocked"
    left = (job.leased_until.replace(tzinfo=UTC) - datetime.now(UTC)).total_seconds()
    assert 4 * 60 < left <= 5 * 60, f"blocked 的耐心落下来是 {left:.0f}s，不是 5 分钟"


def test_the_proxy_test_patience_is_much_shorter_than_the_fetch_one(db):
    """★ 判据：代理测试的耐心必须**明显短于**取件的。

    它是单跳（开一个探针页、回报一次），没有取件那条 `MAX_RESUME_RECHECKS` 的复查
    循环。跟着取件用同一个数，会让一次卡住的测试把按钮按住 2 小时——而这道闸正是
    ②.c 要修的东西，别用一个过长的耐心把它修回去。
    """
    assert PATIENCE_FOR_PROXY_TEST_SECONDS < PATIENCE_FOR_EXTENSION_SECONDS / 10
