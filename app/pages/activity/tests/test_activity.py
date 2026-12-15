"""`GET /activity` 的测试。

★ **刻意不 import `app/pages/library/tests` 里的那些助手。** 跨 page 模块
import 是架构硬约束禁止的（lint 规则 7 会把 `app/pages/library` 整个挪开再跑
全套测试），所以这里只用 HTTP 注册 + `domain/jobs` 直接建 job——domain 谁都可以
import。代价是注册那四行抄了一遍，换来的是这一包测试不依赖另一个页面活着。

拿 session 的写法：`client.app.dependency_overrides[db_dep]()`。
★ **不能用 `next(db_dep())`**——那个会连到生产的 `data/dev.sqlite3`，而测试
客户端把 `db` 覆盖成了内存工厂（§76 踩过）。
"""

from __future__ import annotations

from app.pages.activity.page import JOB_KIND_LABELS, progress_text
from app.shell.deps import db as db_dep
from domain.accounts import AccountDTO, verify_password
from domain.jobs import create_job, transition
from features.ai_enrichment import JOB_KIND_BULK_ASSESS
from features.metadata_lookup import JOB_KIND_BULK_REFRESH_METADATA
from infra.db import bind_test_tenant

PASSWORD = "pw-activity-1"

#: 这一包测试自己要把 job 推到别的状态，而 `transition` 的 `allowed` 是必填的
#: （故意的：转移表归声明它的那个 feature）。测试不是 feature，所以这里给一张
#: 够用的最小表——它**不该**从哪个 feature import 一张来，那会让这一包测试
#: 跟着那个 feature 的转移规则一起变，而这里要验的和转移规则无关。
_STATES = {
    "queued": {"running"},
    "running": {"blocked", "succeeded", "failed"},
    "blocked": {"running", "failed"},
}


def _register(client, *, username, email):
    return client.post(
        "/register",
        data={"username": username, "email": email, "password": PASSWORD, "confirm_password": PASSWORD},
    )


def _session(client):
    """当前这个测试客户端用的那个内存 session（用完要 close，见下面的 helper）。"""
    return client.app.dependency_overrides[db_dep]()


def _account_id(client, username: str) -> int:
    """注册完之后把账号 id 取出来，好直接建 job。

    走 `verify_password` 而不是另找一个"按用户名查账号"的函数——`domain/accounts`
    的对外表面上压根没有后者，而为了测试去加一个公开函数是让生产代码为测试
    让路。这里本来就有密码。
    """
    gen = _session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        account = verify_password(session, username_or_email=username, password=PASSWORD)
        assert isinstance(account, AccountDTO)
        return account.id
    finally:
        gen.close()


def _queue_job(client, *, account_id, kind, counts=None, status=None, library_id=None) -> int:
    gen = _session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        job = create_job(
            session, account_id=account_id, kind=kind, library_id=library_id, counts=counts
        )
        if status is not None:
            for step in ("running",) if status == "blocked" else ():
                transition(session, job.id, step, allowed=_STATES)
            transition(
                session,
                job.id,
                status,
                allowed=_STATES,
                # `blocked` 在生产里一定带着一个"球在你那边"的 reason
                # （`captcha_required` 是唯一一个，见 `HUMAN_ACTION_REASONS`）。
                # 不给的话这一包测试会在一个现实中不存在的形状上跑。
                reason="captcha_required" if status == "blocked" else None,
                # 切 `blocked` 时 `patience_seconds` 是必填的（§79.7）。这一包测试
                # 不关心耐心多长，给一个够大的数就行。
                patience_seconds=3600 if status == "blocked" else None,
            )
        session.commit()
        return job.id
    finally:
        gen.close()


# ── 接口本身 ─────────────────────────────────────────────────────────────


def test_a_queued_job_shows_up_with_a_human_label(client):
    """★★ 这是这一轮的要害：**接口不认 kind**。

    它没有一张"哪些 kind 算后台任务"的清单，问的是 `list_active_jobs`
    （「还有什么没跑完」）。所以往 worker 表里加一行之后这一层一个字都不用改。
    """
    _register(client, username="actqueue", email="actqueue@example.org")
    account_id = _account_id(client, "actqueue")
    job_id = _queue_job(
        client, account_id=account_id, kind=JOB_KIND_BULK_REFRESH_METADATA,
        counts={"total": 7, "done": 0, "failed": 0},
    )

    payload = client.get("/activity").json()

    assert [job["id"] for job in payload["running"]["jobs"]] == [job_id]
    assert payload["running"]["jobs"][0]["label"] == "补元数据"
    assert payload["running"]["jobs"][0]["status"] == "queued"
    assert "补元数据 0 / 7" in payload["running"]["text"]
    # 没有在等人的事 → 徽章不该亮，类别列表是空的（图标于是整个不显示）。
    assert payload["attention"] == {"count": 0, "categories": []}
    assert payload["fingerprint"] == f"{job_id}:queued:0"


def test_a_finished_job_disappears(client):
    """★ 终态的 job **不在**里面。

    这条断言承重的是「跑完了」用的是 `TERMINAL_STATUSES` 而不是硬写的
    `("queued", "running")`：两条路在今天的状态集上结果一样，所以要能分辨就得
    真的让一条 job 走到终态再问一次。
    """
    _register(client, username="actdone", email="actdone@example.org")
    account_id = _account_id(client, "actdone")
    job_id = _queue_job(
        client, account_id=account_id, kind=JOB_KIND_BULK_ASSESS,
        counts={"total": 2, "done": 2, "failed": 0}, status="running",
    )
    assert [j["id"] for j in client.get("/activity").json()["running"]["jobs"]] == [job_id]

    gen = _session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        transition(session, job_id, "succeeded", allowed=_STATES)
        session.commit()
    finally:
        gen.close()

    assert client.get("/activity").json() == {
        "running": {"jobs": [], "text": ""},
        "attention": {"count": 0, "categories": []},
        "imports": [],
        "fingerprint": "",
    }


def test_one_account_cannot_see_another_accounts_work(client):
    """★ 归属。这里**没有**"换个 id 就能看别人的"那种洞可堵——接口不收任何
    标识符，范围完全由 cookie 里那个账号决定。所以钉的是另一件事：B 登录之后
    看到的是**空**，而不是 A 那条。

    这条测试必须建两个账号：只有一个账号时"按 account_id 过滤"和"压根不过滤"
    结果一模一样（§66.2/§74.5 那个形状）。
    """
    _register(client, username="actmine", email="actmine@example.org")
    mine = _account_id(client, "actmine")
    _queue_job(
        client, account_id=mine, kind=JOB_KIND_BULK_ASSESS, counts={"total": 3, "done": 0},
    )
    assert len(client.get("/activity").json()["running"]["jobs"]) == 1

    client.cookies.clear()
    _register(client, username="actother", email="actother@example.org")

    assert client.get("/activity").json()["running"]["jobs"] == []


# ── 那张「人话」表 ───────────────────────────────────────────────────────


def test_every_kind_the_worker_handles_has_a_human_label():
    """★★ worker 表里加一行、这里忘了加一行 → 用户在横幅上看到 `fulltext_batch`。

    这条检查**能失败**（这是它存在的全部理由）：`handled_kinds()` 是从
    `app/worker/registry._TABLE` 算出来的，所以它跟着那张表走，不是跟着我手抄的
    一份清单走。
    """
    from app.worker.registry import handled_kinds

    kinds = handled_kinds()
    assert kinds, "worker 一个 kind 都不认，这条检查就什么都没验证"
    missing = [kind for kind in kinds if kind not in JOB_KIND_LABELS]
    assert not missing, f"这些 kind 没有人话名字：{missing}"


# ── 那一句话 ─────────────────────────────────────────────────────────────


class _Job:
    """只给 `progress_text` 用的最小替身：它只读 kind/status/counts。"""

    def __init__(self, kind, counts, status="running"):
        self.kind = kind
        self.counts = counts
        self.status = status


def test_the_text_counts_every_key_except_the_denominator(client):
    """★★ 「已经处理了几件」**不认具体的键名**。

    每个 kind 的键都不一样（补元数据 done/failed、取全文 done/skipped/awaiting/
    failed、改名 renamed/unchanged/failed）。列举键名的话这里就成了第二个"有哪些
    kind"的住处，而漏一个键的症状是进度永远差那么一点、**而且不报错**。

    所以这一条拿一个**根本没在表里**的键名来验：规则是"除了 total 以外全算"。
    """
    text = progress_text([_Job(JOB_KIND_BULK_REFRESH_METADATA, {"total": 10, "zzz": 4})])
    assert "补元数据 4 / 10" in text


# ── ③.1：一个请求两个答案（2026-10-30）──────────────────────────────────────


def _blocked_job(client, account_id, kind) -> int:
    return _queue_job(client, account_id=account_id, kind=kind, status="blocked")


def test_a_job_waiting_for_me_is_not_reported_as_running(client):
    """★★ 承重：`blocked` 的任务**不许**出现在「后台正在跑」里。

    那句话会变成假话：横幅上写着"后台正在跑：取全文 0 / 1"，而后台一个字节都没在
    动，球在用户那边。这个洞是加 `blocked`（§79）那一轮带进来的——在那之前
    `list_active_jobs` 回的东西确实都在跑，`progress_text` 直接拿它就对。
    """
    _register(client, username="actsplit", email="actsplit@example.org")
    account_id = _account_id(client, "actsplit")
    job_id = _blocked_job(client, account_id, JOB_KIND_BULK_ASSESS)

    payload = client.get("/activity").json()

    assert payload["running"]["jobs"] == []
    assert payload["running"]["text"] == "", "后台没在跑，就一个字都别说"
    assert payload["attention"]["count"] == 1
    assert [item["job_id"] for c in payload["attention"]["categories"] for item in c["items"]] == [
        job_id
    ]


# ── ③.2：去重那一类（2026-10-30）────────────────────────────────────────────
#
# ★ 两种范围刻意不一样：`blocked` 的 job 按**账号**，去重候选按**当前这个库**。
#   重复是一个库内部的事实，而合并动作只能在那个库里做；拿别的库的候选来显示是个
#   死胡同。详见 `app/pages/activity/attention.py` 的模块注释。


def _library_with_a_duplicate_pair(client, account_id, *, name="dup-lib") -> tuple[int, int]:
    """建一个库 + 两篇文献 + 一条 pending 的疑似重复。回 (library_id, candidate_id)。"""
    from domain.libraries import create_library
    from domain.works import create_work, record_duplicate_candidate

    gen = _session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        library = create_library(session, owner_account_id=account_id, name=name)
        bind_test_tenant(session, account_id, library.id)
        left = create_work(session, library_id=library.id, title="同一篇 A")
        right = create_work(session, library_id=library.id, title="同一篇 B")
        candidate = record_duplicate_candidate(
            session,
            library_id=library.id,
            work_id=left.id,
            candidate_work_id=right.id,
            reason="same_doi",
        )
        session.commit()
        return library.id, candidate.id
    finally:
        gen.close()


def test_pending_duplicates_show_up_as_their_own_category(client):
    """★ 去重是一个类别，条目里带着左右两篇的标题（popup 里要能看出判什么）。"""
    _register(client, username="actdup", email="actdup@example.org")
    account_id = _account_id(client, "actdup")
    library_id, candidate_id = _library_with_a_duplicate_pair(client, account_id)

    attention = client.get(f"/activity?library={library_id}").json()["attention"]

    assert attention["count"] == 1
    assert [c["key"] for c in attention["categories"]] == ["dedupe"]
    item = attention["categories"][0]["items"][0]
    assert item["candidate_id"] == candidate_id
    assert {item["left"]["title"], item["right"]["title"]} == {"同一篇 A", "同一篇 B"}
    # ★ 动作的 URL 由服务端拼好（库前缀只有一个住处），前端不自己拼。
    assert item["dismiss_url"].endswith(f"/dedupe/{candidate_id}/dismiss")
    assert item["merge_url"].endswith(f"/dedupe/{candidate_id}/merge")
    assert item["dismiss_url"].startswith(f"/l/dup-lib-{library_id}/")


def test_one_account_cannot_read_another_accounts_duplicates(client):
    """★★ 承重：`library` 是用户传进来的查询参数。

    不校验的话，A 拿 B 的库 id 一问就能读到 B 库里那些文献的**标题**。
    判据必须是 `resolve_scope`（整个多库隔离模型的唯一入口），不是"库存不存在"。
    """
    _register(client, username="actowner", email="actowner@example.org")
    owner_id = _account_id(client, "actowner")
    library_id, _ = _library_with_a_duplicate_pair(client, owner_id)
    assert client.get(f"/activity?library={library_id}").json()["attention"]["count"] == 1

    client.get("/logout")
    _register(client, username="actsnoop", email="actsnoop@example.org")

    attention = client.get(f"/activity?library={library_id}").json()["attention"]
    assert attention == {"count": 0, "categories": []}, "别人的库，一个字都不该漏"


# ── ③.3：服务端把「去解决」那条链接拼好（2026-10-30）──────────────────────


def test_a_blocked_fetch_carries_a_clickable_resolve_url(client):
    """★★ 「去解决」那条 URL 由**服务端**拼，前端不自己拼。

    那条路由的形状是 `/l/<slug>-<id>/works/<work_id>/fulltext/<job_id>/resume`，而
    库前缀只有 `app/shell/liburl.library_path` 一个住处。前端拼的话是第二个住处，
    而且它拿不到库名、只能拼出 `/l/-33/`——能用，但 URL 里就看不出是哪个库了。
    """
    from domain.libraries import create_library
    from domain.traces import create_trace
    from domain.works import create_work
    from features.fulltext import JOB_KIND_FULLTEXT

    _register(client, username="actresolve", email="actresolve@example.org")
    account_id = _account_id(client, "actresolve")

    gen = _session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        library = create_library(session, owner_account_id=account_id, name="wall lib")
        bind_test_tenant(session, account_id, library.id)
        work = create_work(session, library_id=library.id, title="被挡住的那篇")
        job = create_job(
            session, account_id=account_id, kind=JOB_KIND_FULLTEXT, library_id=library.id
        )
        transition(session, job.id, "running", allowed=_STATES)
        transition(
            session, job.id, "blocked", reason="captcha_required",
            allowed=_STATES, patience_seconds=3600,
        )
        create_trace(
            session, account_id=account_id, library_id=library.id, work_id=work.id,
            job_id=job.id, source_url="https://example.com/article",
        )
        session.commit()
        library_id, work_id, job_id = library.id, work.id, job.id
    finally:
        gen.close()

    attention = client.get("/activity").json()["attention"]

    assert attention["count"] == 1
    item = attention["categories"][0]["items"][0]
    assert item["work_id"] == work_id
    assert item["title"] == "被挡住的那篇", "popup 里要看得出是哪一篇"
    assert item["resolve_url"] == f"/l/wall-lib-{library_id}/works/{work_id}/fulltext/{job_id}/resume"
