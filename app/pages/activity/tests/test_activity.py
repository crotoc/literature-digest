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

from app.pages.activity.page import JOB_KIND_LABELS, label_of, progress_text
from app.shell.deps import db as db_dep
from domain.accounts import AccountDTO, verify_password
from domain.jobs import create_job, transition, update_counts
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


def test_a_quiet_account_gets_an_empty_answer_and_nothing_to_poll(client):
    """★ 什么都没在跑的时候回空，**而且指纹是空串**。

    指纹是调度器「还值得继续盯吗」的判据，空 = 这一页的探针会回 null、调度器
    连定时器都不留。这一条和下一条配对：同一个接口在排了队之后确实会回东西，
    所以这不是一条恒真的断言（§39.J17）。
    """
    _register(client, username="actquiet", email="actquiet@example.org")

    payload = client.get("/activity").json()

    assert payload == {
        "running": {"jobs": [], "text": ""},
        "attention": {"count": 0, "categories": []},
        "fingerprint": "",
    }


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
        "fingerprint": "",
    }


def test_the_fingerprint_moves_when_the_counts_move(client):
    """★★ 指纹是「有没有进展」的判据，所以 counts 一涨它必须变。

    不变的话调度器会以为卡住了、连着 3 轮之后放手——而任务其实正在跑，用户
    看到的是一个停在半路的进度。所以这条断言比"指纹里有 job id"重要得多。
    """
    _register(client, username="actfp", email="actfp@example.org")
    account_id = _account_id(client, "actfp")
    job_id = _queue_job(
        client, account_id=account_id, kind=JOB_KIND_BULK_REFRESH_METADATA,
        counts={"total": 9, "done": 0, "failed": 0}, status="running",
    )
    before = client.get("/activity").json()

    gen = _session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        update_counts(session, job_id, {"total": 9, "done": 4, "failed": 1})
        session.commit()
    finally:
        gen.close()

    after = client.get("/activity").json()
    assert before["fingerprint"] != after["fingerprint"]
    assert "补元数据 5 / 9（1 件失败）" in after["running"]["text"]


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


def test_it_wants_a_login_and_says_so_without_any_html(client):
    """★ 这段响应会被塞进导航栏那个元素里，回登录页的 HTML 等于把登录表单注进
    横幅（和 `/settings/logs/fragment`、原来那条 `/ai-review/progress` 同一条，
    §33.6）。"""
    _register(client, username="actanon", email="actanon@example.org")
    client.cookies.clear()

    response = client.get("/activity")

    assert response.status_code == 401
    assert "<html" not in response.text.lower()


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


def test_an_unknown_kind_falls_back_to_the_raw_string():
    """认不出来就把原始 kind 原样交出去。编一句"未知任务"会把一条**该被看见的**
    异常（比如一条请求半路炸掉、留在 running 上的同步批量 job）藏起来。"""
    assert label_of("something_nobody_registered") == "something_nobody_registered"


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


def test_the_text_merges_jobs_of_the_same_kind(client):
    """同时排了两批，用户想知道的是"点评这件事到哪了"，不是"第 12 号 job 到哪了"。"""
    text = progress_text([
        _Job(JOB_KIND_BULK_ASSESS, {"total": 3, "done": 1}),
        _Job(JOB_KIND_BULK_ASSESS, {"total": 5, "done": 2}),
    ])
    assert text == "后台正在跑：AI 点评 3 / 8"


def test_two_kinds_with_the_same_human_name_become_one_line(client):
    """★ 分组的键是**人话名字**，不是 kind。

    `fulltext`（卡片上点的单篇）和 `fulltext_batch`（批量排的）是两个 kind、
    同一个名字「取全文」。按 kind 分组会给用户两条一模一样的「取全文」，
    而他问的是"后台在干什么"。

    这条测试必须用**两个不同的 kind**——同一个 kind 的两条 job 在"按 kind 分"
    和"按名字分"两种实现下结果一样，断言分辨不出来（§63.3 那个形状）。
    """
    from features.fulltext import JOB_KIND_BULK_FULLTEXT, JOB_KIND_FULLTEXT

    text = progress_text([
        _Job(JOB_KIND_FULLTEXT, {"total": 1, "done": 1}),
        _Job(JOB_KIND_BULK_FULLTEXT, {"total": 20, "done": 3}),
    ])
    assert text == "后台正在跑：取全文 4 / 21"
    assert text.count("取全文") == 1


def test_the_text_says_queued_separately_from_running(client):
    """排着队还没被 worker 捡起来，和"正在跑"不是一回事——别让用户以为卡住了。"""
    queued = progress_text([_Job(JOB_KIND_BULK_ASSESS, {"total": 4}, status="queued")])
    running = progress_text([_Job(JOB_KIND_BULK_ASSESS, {"total": 4}, status="running")])
    assert "排队中" in queued
    assert "排队中" not in running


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


def test_the_badge_counts_items_not_categories(client):
    """★ 徽章上的数字是**积压几件**，不是分了几类。

    用户问的是"有几条等着我"。按类别数的话，三篇卡住的文献只会显示 1。
    """
    _register(client, username="actbadge", email="actbadge@example.org")
    account_id = _account_id(client, "actbadge")
    for _ in range(3):
        _blocked_job(client, account_id, JOB_KIND_BULK_ASSESS)

    attention = client.get("/activity").json()["attention"]

    assert attention["count"] == 3
    assert len(attention["categories"]) == 1
    assert attention["categories"][0]["count"] == 3


def test_two_kinds_with_the_same_human_name_become_one_category(client):
    """★ 类别按**人话名字**分，和横幅同一个口径。

    `fulltext` 和 `fulltext_batch` 都叫「取全文」，按 kind 分会让 popup 里出现两条
    一模一样的类别。
    """
    from features.fulltext import JOB_KIND_BULK_FULLTEXT, JOB_KIND_FULLTEXT

    assert label_of(JOB_KIND_FULLTEXT) == label_of(JOB_KIND_BULK_FULLTEXT)
    _register(client, username="actcat", email="actcat@example.org")
    account_id = _account_id(client, "actcat")
    _blocked_job(client, account_id, JOB_KIND_FULLTEXT)
    _blocked_job(client, account_id, JOB_KIND_BULK_FULLTEXT)

    attention = client.get("/activity").json()["attention"]

    assert [c["label"] for c in attention["categories"]] == ["取全文"]
    assert attention["categories"][0]["count"] == 2


def test_different_things_waiting_on_me_are_different_categories(client):
    """不同的事分成不同类别——用户要的就是"点开分了不同的类别"。"""
    _register(client, username="actcats", email="actcats@example.org")
    account_id = _account_id(client, "actcats")
    _blocked_job(client, account_id, JOB_KIND_BULK_ASSESS)
    _blocked_job(client, account_id, JOB_KIND_BULK_REFRESH_METADATA)

    attention = client.get("/activity").json()["attention"]

    assert attention["count"] == 2
    assert sorted(c["label"] for c in attention["categories"]) == ["AI 点评", "补元数据"]
    assert all(c["count"] == 1 for c in attention["categories"])


def test_a_category_disappears_when_it_is_emptied(client):
    """★★ 「点完空了这个提醒就消失了」——用户的原话。

    不需要任何清理逻辑：类别是**按现有条目算出来的**，处理完最后一条它自然就不在
    列表里了。这一条和上面几条配对，所以不是恒真断言：同一个账号上先有 1 再有 0。
    """
    _register(client, username="actempty", email="actempty@example.org")
    account_id = _account_id(client, "actempty")
    job_id = _blocked_job(client, account_id, JOB_KIND_BULK_ASSESS)
    assert client.get("/activity").json()["attention"]["count"] == 1

    gen = _session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        transition(session, job_id, "failed", allowed=_STATES)
        session.commit()
    finally:
        gen.close()

    attention = client.get("/activity").json()["attention"]
    assert attention == {"count": 0, "categories": []}, "空了就该整个消失，图标跟着不显示"


def test_the_fingerprint_covers_the_things_waiting_on_me_too(client):
    """★ 指纹要盖住 `blocked` 那些。

    不盖的话：一条卡住的任务被解开（或者耐心用完被钉成失败）时指纹不变，调度器
    以为"没进展"、三轮之后放手，徽章就一直停在旧数字上。
    """
    _register(client, username="actfp", email="actfp@example.org")
    account_id = _account_id(client, "actfp")
    job_id = _blocked_job(client, account_id, JOB_KIND_BULK_ASSESS)
    before = client.get("/activity").json()["fingerprint"]
    assert before, "有事等着我，指纹不该是空的"

    gen = _session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        transition(session, job_id, "running", allowed=_STATES)
        session.commit()
    finally:
        gen.close()

    assert client.get("/activity").json()["fingerprint"] != before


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


def test_without_a_library_the_dedupe_category_is_absent(client):
    """★ 不带 `library` 参数（设置页就是这样）→ 那一类**整类不出现**。

    不是回 `count: 0`：空类别不进列表，和"这一类处理空了"同一个表现。
    """
    _register(client, username="actnolib", email="actnolib@example.org")
    account_id = _account_id(client, "actnolib")
    _library_with_a_duplicate_pair(client, account_id)

    assert client.get("/activity").json()["attention"] == {"count": 0, "categories": []}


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


def test_a_library_id_that_does_not_exist_does_not_break_the_stack(client):
    """不存在的库 id 不报错——报错会让栈那个图标因为一个无关参数整个瘫掉。"""
    _register(client, username="actghost", email="actghost@example.org")

    response = client.get("/activity?library=999999")

    assert response.status_code == 200
    assert response.json()["attention"] == {"count": 0, "categories": []}


def test_the_badge_adds_up_jobs_and_duplicates(client):
    """★ 徽章是**所有类别的条目数之和**，不是某一类的。"""
    _register(client, username="actsum", email="actsum@example.org")
    account_id = _account_id(client, "actsum")
    library_id, _ = _library_with_a_duplicate_pair(client, account_id)
    _blocked_job(client, account_id, JOB_KIND_BULK_ASSESS)
    _blocked_job(client, account_id, JOB_KIND_BULK_ASSESS)

    attention = client.get(f"/activity?library={library_id}").json()["attention"]

    assert attention["count"] == 3
    assert sorted(c["count"] for c in attention["categories"]) == [1, 2]


def test_the_dedupe_category_disappears_when_the_last_pair_is_resolved(client):
    """★★ 「点完空了这个提醒就消失了」——在去重这一类上也成立。"""
    from domain.works import resolve_duplicate_candidate

    _register(client, username="actgone", email="actgone@example.org")
    account_id = _account_id(client, "actgone")
    library_id, candidate_id = _library_with_a_duplicate_pair(client, account_id)
    assert client.get(f"/activity?library={library_id}").json()["attention"]["count"] == 1

    gen = _session(client)
    session = next(gen)
    bind_test_tenant(session, account_id, library_id)
    try:
        resolve_duplicate_candidate(session, candidate_id, status="dismissed")
        session.commit()
    finally:
        gen.close()

    assert client.get(f"/activity?library={library_id}").json()["attention"] == {
        "count": 0,
        "categories": [],
    }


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


def test_a_blocked_job_without_a_trace_gets_no_button(client):
    """★ 拿不到动作地址就**不给**地址，不编一个。

    popup 那边看见 `resolve_url` 是空的就只显示一行字、不画按钮——画一个点了 404
    的按钮比没有按钮更坏。
    """
    _register(client, username="actnotrace", email="actnotrace@example.org")
    account_id = _account_id(client, "actnotrace")
    _blocked_job(client, account_id, JOB_KIND_BULK_ASSESS)

    item = client.get("/activity").json()["attention"]["categories"][0]["items"][0]

    assert item["resolve_url"] == ""
    assert item["work_id"] is None
    assert item["reason"] == "captcha_required", "没有按钮，至少把原因说出来"
