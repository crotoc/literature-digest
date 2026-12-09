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
    claim_next_job,
    get_job,
    list_child_jobs,
    list_jobs,
)
from domain.jobs.models import Job
from domain.jobs.service import TERMINAL_STATUSES
from features.fulltext import (
    FULLTEXT_BATCH_SIZE,
    FULLTEXT_TRANSITIONS,
    JOB_KIND_BULK_FULLTEXT,
    JOB_KIND_FULLTEXT,
    JOB_KIND_PROXY_TEST,
    MAX_RESUME_RECHECKS,
    REASON_ACCESS_RESTRICTED,
    REASON_AWAITING_RESUME,
    REASON_CAPTCHA_REQUIRED,
    REASON_FETCH_EXHAUSTED,
    REASON_FETCHING,
    REASON_PDF_FOUND,
    REASON_PROXY_NOT_SIGNED_IN,
    REASON_PROXY_OK,
    REASON_PROXY_PROBE,
    REASON_PROXY_RETRY,
    REASON_RECHECK,
    REASON_RESUME_REQUESTED,
    REASON_RESUME_TIMED_OUT,
    active_proxy,
    add_proxy,
    cancel_fulltext_job,
    enqueue_bulk_fulltext,
    initiate_fulltext_download,
    latest_states_for_works,
    list_pending_for_extension,
    next_command_for_job,
    proxy_test_status,
    record_observation,
    record_upload,
    request_resume,
    run_bulk_fulltext_job,
    start_proxy_test,
)
from features.fulltext.service import (
    PATIENCE_FOR_EXTENSION_SECONDS,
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
    # `_proxy_target_url` 先试直拼主机名（`_direct_proxy_url`），不是 `/login?url=`
    # 那条重定向——同一条资源，直拼更快也更稳（见 `_direct_proxy_url` 的说明）。
    assert command.url == "https://example-com.proxy.library.vanderbilt.edu/article/1"
    assert command.hint == "fresh"

    # 代理页上找到了 PDF → 正常往下走，用户全程没被打扰
    record_observation(
        db, job_id, {"url": command.url, "found_pdf_links": [PDF_URL]}, account_id=ACCOUNT
    )
    assert get_job(db, job_id).reason == REASON_PDF_FOUND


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
    # 直拼主机名那条（`_direct_proxy_url`），不是 `/login?url=` 那条重定向。
    assert proxied.url == "https://example-com.proxy.library.vanderbilt.edu/article/1"
    assert get_job(db, job_id).reason == REASON_FETCHING  # 回到"等扩展去开那一页"


# ── ①.b 「代理会话此刻通不通」只有一个住处，而且只有强证据能写它 ──────────
#
# 上一轮实跑 175 篇白跑，病根不是没地方记这个事实——`download_proxy` 上的
# `last_check_*` 一直在那儿、设置页也一直在读它——而是**取件撞墙时谁都不往那里
# 写**。下面四条把「谁有资格写」钉住，四条必须一起看才看得出判据：
# 两条强证据（两个方向）+ 两条看着像证据其实不是的。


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
    # **写取件实际走的那条代理路的主机。** `_current_target_url` 现在先拼直改写
    # 主机名那条（`_direct_proxy_url`），不是 `/login?url=` 那条重定向——同一个
    # `example.com` 落地主机本来就该是 `example-com.proxy.library.vanderbilt.edu`，
    # 不是代理自己的裸主机名（旧断言 `proxy.library.vanderbilt.edu` 只是
    # `/login?url=` 那条路**恰好**把代理自己的主机名留在了地址里，不是这一栏
    # 本该回答的事）。
    assert status.landed_host == "example-com.proxy.library.vanderbilt.edu"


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
