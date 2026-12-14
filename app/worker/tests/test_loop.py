"""worker 循环的测试。

这里的 handler 全是**测试自己登记**的假 handler（`registered` 这个 fixture 把
`registry.HANDLERS` 临时换掉），所以这一套不依赖任何真实 feature——"哪个 kind
真的登记了"由那个 feature 自己的测试和实跑脚本管。
"""

import os
import signal
import time

import pytest

import app.worker.intent_pipeline as intent_pipeline
import app.worker.loop as loop
import app.worker.registry as registry
import infra.worker_wake as worker_wake
from app.worker.loop import Stopping, run_one_job, tick, worker_id
from app.worker.registry import Handler, handled_kinds, handler_for
from domain.jobs import claim_next_job, create_job, get_job, transition

ACCOUNT = 1
KIND = "zz_fake_kind"

# 假 handler 的转移表，形状和每个 feature 在自己 contract.py 里声明的那种一样
FAKE_TRANSITIONS = {
    "queued": {"running", "cancelled"},
    "running": {"succeeded", "failed"},
}


def _handler(run, *, kind=KIND, timeout_seconds=0):
    return Handler(kind=kind, run=run, transitions=FAKE_TRANSITIONS, timeout_seconds=timeout_seconds)


@pytest.fixture()
def registered(monkeypatch):
    """把 HANDLERS 换成测试自己说的那张表，跑完还原。

    `handled_kinds()` / `handler_for()` 都是在**调用时**读 `registry.HANDLERS`
    的，所以换掉那个 dict 就够了，不用动 loop 模块。
    """

    def _register(*handlers):
        table = {handler.kind: handler for handler in handlers}
        monkeypatch.setattr(registry, "HANDLERS", table)
        return table

    return _register


@pytest.fixture()
def no_schedules(monkeypatch):
    """把「放定时」那一步掐掉——不这么做的话每个不相关的测试都要先造出一个
    真实可用的 intent + 已编译检索式 + AI 连接，`enqueue_due_intents` 才不会
    在校验那一步就报错。

    刻意**不是 autouse**：`test_the_schedule_chain_is_actually_wired_to_intent_pipeline`
    盯的就是 `loop.enqueue_due_intents` 本人，被 autouse 换掉的话那条测试验的是桩。
    """
    monkeypatch.setattr(loop, "enqueue_due_intents", lambda db, **kw: [])


def _queue(db, *, kind=KIND, payload=None):
    return create_job(db, account_id=ACCOUNT, kind=kind, payload=payload or {})


# ── registry ──────────────────────────────────────────────────────────────


def test_an_unregistered_kind_has_no_handler():
    assert handler_for("zz_nobody_registered_this") is None


def test_handled_kinds_is_sorted(registered):
    registered(_handler(lambda db, job: None, kind="b"), _handler(lambda db, job: None, kind="a"))
    assert handled_kinds() == ("a", "b")


def test_registering_the_same_kind_twice_is_refused():
    """★ 后一行会静默盖掉前一行，那是看不见的丢功能。"""
    twice = _handler(lambda db, job: None)
    with pytest.raises(RuntimeError, match="登记了两次"):
        registry._build((twice, twice))


def test_the_real_table_builds(registered):
    """★ 真表自己得建得出来（撞 kind 的话这条会红），而且 `HANDLERS` 和它一致。"""
    assert registry._build(registry._TABLE) == {h.kind: h for h in registry._TABLE}


def test_every_handler_fits_inside_the_lease():
    """★★ 每个 handler 的超时都必须 < 租约时长。

    反过来的话，一条**正常但很慢**的 job 会被**自己这个进程**的扫租约那一步
    标成 `worker_lost`——表现成"跑着跑着自己失败了"，而日志里什么错都没有。
    2026-10-24 登记第一个真 handler（批量点评，3600 秒）时就撞上了这条：
    当时 `LEASE_SECONDS` 是 900。
    """
    too_slow = {
        handler.kind: handler.timeout_seconds
        for handler in registry.HANDLERS.values()
        if handler.timeout_seconds >= loop.LEASE_SECONDS
    }
    assert not too_slow, (
        f"这些 handler 的超时 >= 租约（{loop.LEASE_SECONDS} 秒）：{too_slow}。"
        f"要么把它改快，要么把 LEASE_SECONDS 调宽。"
    )


#: 一篇最坏按一分钟算。★ **这个数只住在这里**：它不是配置，是"多慢算慢"的那个
#: 口径，而口径的住处就是用它的那条断言。写进生产代码的话会变成一个没人读的常量。
WORST_CASE_SECONDS_PER_PAPER = 60


def test_a_full_batch_fits_inside_the_handler_timeout():
    """★★ 一整批取全文必须装得进这条 handler 的超时。

    `FULLTEXT_BATCH_SIZE`（一批几篇）和 `timeout_seconds`（一批最多跑多久）是
    **一对**，但它们住在两个文件里（`features/fulltext` 和 `app/worker/registry`），
    所以没有哪一行代码能自己发现这一对对不上。调大任何一个而忘了另一个的症状是：
    一条**正常但很慢**的 job 跑到一半被自己这个进程的扫租约标成 `worker_lost`，
    日志里什么错都没有——和「忘了登记 kind」、「忘了重启 worker」长得一模一样。

    2026-11-02 之前对面那个数叫 `MAX_FULLTEXT`、住在 `app/api/v1/exe.py`，语义是
    「选超了就 413」；那时候这条乘积**没有测试钉着**，靠的是两处注释里互相说
    「它们是一对」。现在切批之后一批的篇数由 `enqueue_bulk_fulltext` 自己决定，
    用户选多少都不会越界，于是这条算术成了唯一还拦着东西的地方。
    """
    from features.fulltext import FULLTEXT_BATCH_SIZE, JOB_KIND_BULK_FULLTEXT

    handler = registry.HANDLERS[JOB_KIND_BULK_FULLTEXT]
    worst_case = FULLTEXT_BATCH_SIZE * WORST_CASE_SECONDS_PER_PAPER
    assert worst_case <= handler.timeout_seconds, (
        f"一批 {FULLTEXT_BATCH_SIZE} 篇 × 最坏 {WORST_CASE_SECONDS_PER_PAPER} 秒 = "
        f"{worst_case} 秒，装不进 handler 的 {handler.timeout_seconds} 秒超时。"
        f"要么把 FULLTEXT_BATCH_SIZE 调小，要么把 timeout_seconds 调大"
        f"（但它必须 < LEASE_SECONDS={loop.LEASE_SECONDS}）。"
    )


def test_the_bulk_ai_review_is_actually_registered():
    """★ 第一条真的交给 worker 跑的路径。

    路由那边已经改成"只排队、立刻返回"了——这里没登记的话，那些 job 会永远停
    在 `queued`，而用户看到的是"点了之后什么都不发生"（§10.2 那句原话）。
    """
    from features.ai_enrichment import JOB_KIND_BULK_ASSESS, run_bulk_review_job

    handler = handler_for(JOB_KIND_BULK_ASSESS)
    assert handler is not None
    assert handler.run is run_bulk_review_job
    # 转移表必须含 queued → running，否则 claim 抢完之后收尾那一步会炸
    assert "running" in handler.transitions.get("queued", set())


def test_the_bulk_metadata_refresh_is_actually_registered():
    """★ 和上面那条同一个理由，第二个消费方。

    `app/api/v1/exe.py` 和 `app/pages/library/routes_batch.py` 两个入口都已经改成
    "只排队、立刻返回"了——这里没登记的话，那些 job 会永远停在 `queued`，用户看到
    的是"点了之后什么都不发生"。两条一起断言，所以"这张表被整个清空"也会红。
    """
    from app.worker.registry import _run_bulk_refresh_metadata
    from features.metadata_lookup import JOB_KIND_BULK_REFRESH_METADATA

    handler = handler_for(JOB_KIND_BULK_REFRESH_METADATA)
    assert handler is not None
    #: 登记的是 app 层那段胶水（它决定要不要给「自动」带上 AI 裁决函数），不是 feature 函数本身
    assert handler.run is _run_bulk_refresh_metadata
    assert "running" in handler.transitions.get("queued", set())
    # 转移表是**从那个 feature 的 contract 里 import 的**，不是在表里手抄的。
    # 手抄一份的症状是它慢慢和真实状态机漂开，而漂开的那次没人会发现。
    from features.metadata_lookup import BULK_REFRESH_TRANSITIONS

    assert handler.transitions is BULK_REFRESH_TRANSITIONS


def test_the_bulk_fulltext_is_actually_registered():
    """第三条交给 worker 跑的路径。和上面两条同一个理由。

    ★ 它的 `run` **不是**那个 feature 函数本人，而是这个模块里的一小段胶水
    （`_run_bulk_fulltext`）——那段胶水有两个存在理由，各自都够，见下面两条测试。
    """
    from features.fulltext import FULLTEXT_TRANSITIONS, JOB_KIND_BULK_FULLTEXT

    handler = handler_for(JOB_KIND_BULK_FULLTEXT)
    assert handler is not None
    assert handler.run is registry._run_bulk_fulltext
    assert handler.transitions is FULLTEXT_TRANSITIONS
    assert "running" in handler.transitions.get("queued", set())


def _fulltext_glue_probe(monkeypatch, outcomes):
    """把胶水两头都换成桩，只量中间那段接线。

    两头都是桩是刻意的：`run_bulk_fulltext_job` 真跑要联网下 PDF，
    `rename_attachment_to_template` 真跑要有附件行。**这段胶水本身就只是接线**
    （§63.4 补 `app/api/extension/tests` 时是同一个做法），所以要量的正是
    "它把什么交给了谁"。
    """
    captured = {}
    renamed = []

    def _fake_run(db, job, *, blob_store, transport=None):
        from features.fulltext import BulkFulltextResult

        captured["blob_store"] = blob_store
        captured["job_id"] = job.id
        return BulkFulltextResult(job=job, outcomes=tuple(outcomes))

    def _fake_rename(db, attachment_id, *, account_id):
        renamed.append((attachment_id, account_id))
        return None

    monkeypatch.setattr(registry, "run_bulk_fulltext_job", _fake_run)
    monkeypatch.setattr(registry, "rename_attachment_to_template", _fake_rename)
    return captured, renamed


def test_the_bulk_fulltext_glue_supplies_the_blob_store(monkeypatch, db):
    """★ 胶水的存在理由之一：**worker 不是路由，没法 `Depends(blob_store)`**，
    而 feature 自己不许 import `app/`。所以只能由这一层把那个装配点的结果供上。

    承重的是「它和路由拿的是**同一个单例**」——另建一个 BlobStore 实例的话，
    worker 写进去的字节和 web 进程读出来的就可能不在一个后端里。
    """
    from app.shell.deps import blob_store

    captured, _renamed = _fulltext_glue_probe(monkeypatch, outcomes=())
    job = _queue(db, kind="fulltext_batch")

    registry._run_bulk_fulltext(db, job)

    assert captured["blob_store"] is blob_store()
    assert captured["job_id"] == job.id


def test_the_bulk_fulltext_glue_renames_every_fetched_attachment(monkeypatch, db):
    """★ 胶水的存在理由之二：**「取完全文按模板改名」是跨 feature 的组合**
    （取件在 `features/fulltext`、改名在 `features/uploading`），而 features 之间
    禁止互相 import（lint 规则 4）——只有 app 层能做。

    这条判据原来住在 `app/api/v1/tests` 和 `app/pages/library/tests`（那两个同步
    入口各一条）。2026-10-30 取件进 worker 之后，那两处**量不到它**了，所以判据
    跟着实现搬到这里（§76.6 那条教训：判据要跟着它量得到的那一层走）。

    漏掉这一行的症状：一篇篇点出来的 PDF 按模板命名、一次选 20 篇取出来的不按
    ——同一个设置两种行为，而用户看不出是为什么（§59.2 就是这个病）。
    """
    from features.fulltext import FulltextOutcome

    outcomes = (
        FulltextOutcome(work_id=11, status="succeeded", job_id=91, stage="stored",
                        attachment_id=501),
        FulltextOutcome(work_id=12, status="failed", job_id=92, stage="resolving",
                        attachment_id=None),
    )
    _captured, renamed = _fulltext_glue_probe(monkeypatch, outcomes=outcomes)
    job = _queue(db, kind="fulltext_batch")

    registry._run_bulk_fulltext(db, job)

    # 每条 outcome 都交出去一次——**包括 attachment_id 是 None 的那条**。
    # 「None 就什么都不做」收在 `rename_attachment_to_template` 自己里（§63.1），
    # 让调用方各写一遍 `if ... is not None` 就是把同一个判断分成几份，而漏掉一份
    # 的症状是那条路静悄悄不改名。
    assert renamed == [(501, ACCOUNT), (None, ACCOUNT)]


def test_worker_id_names_a_process():
    wid = worker_id()
    assert ":" in wid and len(wid) <= 64


# ── run_one_job ───────────────────────────────────────────────────────────


def test_nothing_registered_means_nothing_is_claimed(registered, db):
    registered()
    job = _queue(db)
    assert run_one_job(db, wid="w1") is None
    assert get_job(db, job.id).status == "queued"


def test_a_handler_that_returns_marks_the_job_succeeded(registered, db):
    seen = []
    registered(_handler(lambda s, job: seen.append((job.id, job.payload))))
    job = _queue(db, payload={"work_ids": [7]})

    done = run_one_job(db, wid="w1")
    assert done is not None and done.id == job.id
    assert done.status == "succeeded"
    assert seen == [(job.id, {"work_ids": [7]})]


def test_the_handler_gets_the_job_already_running(registered, db):
    statuses = []
    registered(_handler(lambda s, job: statuses.append(job.status)))
    _queue(db)
    run_one_job(db, wid="w1")
    assert statuses == ["running"]


def test_the_write_lock_is_released_before_the_handler_runs(registered, db):
    """★★ §12.2：抢完必须先 commit，再把活交给 handler。

    handler 多半要联网几秒到几十秒。攥着写事务进去的话，web 进程那边用户点任何
    要写库的东西都卡住——§12.2 记过这个真实事故，而 WAL 只能让"读不被写挡住"，
    写和写还是要排队。

    验的是 handler 进门那一刻**手上没有打开的事务**。去掉 `run_one_job` 里那句
    `db.commit()` 这条就会红。
    """
    in_transaction = []
    registered(_handler(lambda s, job: in_transaction.append(s.in_transaction())))
    _queue(db)
    run_one_job(db, wid="w1")
    assert in_transaction == [False]


def test_a_handler_that_raises_marks_the_job_failed(registered, db):
    def boom(s, job):
        raise RuntimeError("假装炸了")

    registered(_handler(boom))
    job = _queue(db)

    done = run_one_job(db, wid="w1")  # ★ 不往外抛，否则一条坏 job 带死整个循环
    assert done.status == "failed"
    assert done.reason == "worker_error"
    assert get_job(db, job.id).finished_at is not None


def test_a_handler_that_finished_the_job_itself_keeps_its_own_reason(registered, db):
    """★ 很多 feature 的 `bulk_*` 自己就会把 job 收到终态并写一个具体的 reason，
    那个 reason 比 worker 能给的"worker_error"有用得多——别盖掉它。"""

    def finishes_itself(s, job):
        transition(s, job.id, "failed", reason="three_of_five_failed", allowed=FAKE_TRANSITIONS)

    registered(_handler(finishes_itself))
    _queue(db)
    done = run_one_job(db, wid="w1")
    assert (done.status, done.reason) == ("failed", "three_of_five_failed")


def test_a_handler_that_succeeded_itself_is_not_re_marked(registered, db):
    def finishes_itself(s, job):
        transition(s, job.id, "succeeded", reason="all_done", allowed=FAKE_TRANSITIONS)

    registered(_handler(finishes_itself))
    _queue(db)
    done = run_one_job(db, wid="w1")
    assert (done.status, done.reason) == ("succeeded", "all_done")


def test_a_handler_that_runs_too_long_is_cut_off(registered, db):
    """★ 超时是**上限不是预算**：超了把这一条标成失败，而不是让它把 worker 占住。"""
    registered(_handler(lambda s, job: time.sleep(3), timeout_seconds=1))
    _queue(db)
    done = run_one_job(db, wid="w1")
    assert (done.status, done.reason) == ("failed", "worker_timeout")


def test_only_registered_kinds_are_claimed(registered, db):
    registered(_handler(lambda s, job: None))
    mine = _queue(db)
    other = _queue(db, kind="zz_some_other_kind")

    assert run_one_job(db, wid="w1").id == mine.id
    assert run_one_job(db, wid="w1") is None
    assert get_job(db, other.id).status == "queued"


# ── 扫租约 ─────────────────────────────────────────────────────────────────


def test_an_expired_lease_is_swept(db):
    """租约给个负数 = 一开始就是过期的，模拟"跑它的那个进程死了"。"""
    job = _queue(db)
    assert claim_next_job(db, kinds=[KIND], worker_id="dead", lease_seconds=-7200) is not None

    assert loop.sweep_lost_jobs(db) == 1
    after = get_job(db, job.id)
    assert (after.status, after.reason) == ("failed", "worker_lost")
    assert after.worker_id == "dead"  # 是谁丢的要留着，这一列就是为了诊断


def test_sweeping_an_idle_queue_does_nothing(db):
    _queue(db)
    assert loop.sweep_lost_jobs(db) == 0


# ── 定时那条链 ─────────────────────────────────────────────────────────────


def test_the_schedule_chain_is_actually_wired_to_intent_pipeline():
    """★★ 这条是这一整轮存在的理由之一。

    `caps/schedule` / `domain/schedules` / `features.discovery.run_due_intents`
    在 2026-10-24 之前全都写好了，但 **`run_due_intents` 没有任何生产调用方**
    ——所以用户在页面上配的 ⏰ 从来没有响过。2026-11-27 这条链路搬到了
    `app/worker/intent_pipeline.enqueue_due_intents`（原因见该模块
    docstring：现在要排队而不是同步跑），这条断言跟着搬，盯的还是同一件事
    ——**接没接上**，不是跑得对不对（后者是 `intent_pipeline` 自己的测试）。
    """
    assert loop.enqueue_due_intents is intent_pipeline.enqueue_due_intents


def test_a_tick_counts_the_schedules_it_fired(registered, db, monkeypatch):
    registered()
    calls = []

    class _Job:
        id = 42

    monkeypatch.setattr(loop, "enqueue_due_intents", lambda s, **kw: calls.append(s) or [_Job()])
    assert tick(db, wid="w1").scheduled == 1
    assert len(calls) == 1


def test_a_schedule_that_blows_up_does_not_kill_the_tick(registered, db, monkeypatch):
    """★ 排队这一步炸了不能把整轮带下去，别的活还得干。"""
    seen = []
    registered(_handler(lambda s, job: seen.append(job.id)))
    _queue(db)

    def boom(s, **kw):
        raise RuntimeError("数据库炸了")

    monkeypatch.setattr(loop, "enqueue_due_intents", boom)
    result = tick(db, wid="w1")
    assert result.scheduled == 0
    assert result.jobs == 1  # 那条 job 照样跑了
    assert len(seen) == 1


# ── tick / 停止 ────────────────────────────────────────────────────────────


def test_a_tick_runs_everything_it_can_reach(registered, no_schedules, db):
    ran = []
    registered(_handler(lambda s, job: ran.append(job.id)))
    for _ in range(3):
        _queue(db)
    assert tick(db, wid="w1").jobs == 3
    assert len(ran) == 3


def test_a_tick_stops_at_the_cap_and_goes_back_to_the_top(registered, no_schedules, db, monkeypatch):
    """★ 队列很长时也要回到循环顶上，否则永远走不到"扫租约"那一步——而扫租约
    正是用来发现自己上一轮死掉的。"""
    monkeypatch.setattr(loop, "MAX_JOBS_PER_TICK", 2)
    registered(_handler(lambda s, job: None))
    for _ in range(5):
        _queue(db)
    assert tick(db, wid="w1").jobs == 2


def test_a_stop_signal_keeps_the_rest_of_the_queue_queued(registered, no_schedules, db):
    registered(_handler(lambda s, job: None))
    job = _queue(db)
    stopping = Stopping()
    stopping.set()

    assert tick(db, wid="w1", stopping=stopping).jobs == 0
    assert get_job(db, job.id).status == "queued"


def test_stopping_starts_out_false_and_latches():
    stopping = Stopping()
    assert not stopping
    stopping.set()
    assert stopping


def test_stopping_wait_returns_immediately_once_set():
    """★ 用 `Event.wait` 而不是 `time.sleep`，所以 SIGTERM 一来立刻醒——
    不然 systemd 停服务要等满一个轮询间隔。"""
    stopping = Stopping()
    stopping.set()
    started = time.monotonic()
    stopping.wait(5)
    assert time.monotonic() - started < 1


# ── SIGUSR1 唤醒：install() 真的接上了信号，wait() 不会把它和停止混在一起 ──────


def test_install_really_binds_sigusr1_to_the_wake_event_not_the_stop_event():
    """`install()` 挂的 SIGUSR1 处理器只碰 `_wake`，不碰 `_event`——"有活儿了"
    不等于"该停了"。之前只有 `Stopping.set()`（两个 Event 一起置位）被测过，
    `install()` 本身绑没绑对信号、绑的是不是只唤醒而不触发停止，没有任何
    测试盯着。"""
    stopping = Stopping()
    original = signal.getsignal(signal.SIGUSR1)
    try:
        stopping.install()
        os.kill(os.getpid(), signal.SIGUSR1)
        started = time.monotonic()
        stopping.wait(5)  # SIGUSR1 应该立刻把这一下 wait() 叫醒
        assert time.monotonic() - started < 1
        assert not stopping  # 但完全不该把"停止"也一起置位
    finally:
        signal.signal(signal.SIGUSR1, original)


def test_a_wake_that_arrives_mid_tick_is_not_lost_only_delayed():
    """SIGUSR1 在 `wait()` 之外（比如正跑着一个 tick）到达时，`_wake` 照样会被
    置位并留到下一次 `wait()`——不会因为"当时没人在等"就把这次唤醒丢掉。"""
    stopping = Stopping()
    original = signal.getsignal(signal.SIGUSR1)
    try:
        stopping.install()
        os.kill(os.getpid(), signal.SIGUSR1)  # 模拟"唤醒信号在 wait() 之外到达"
        time.sleep(0.05)
        started = time.monotonic()
        stopping.wait(5)  # 这次 wait() 不该真的睡满 5 秒
        assert time.monotonic() - started < 1
    finally:
        signal.signal(signal.SIGUSR1, original)


# ── infra.worker_wake：pidfile 的落盘/清理/唤醒 ──────────────────────────────


@pytest.fixture()
def pidfile(monkeypatch, tmp_path):
    """把 `worker_wake._PIDFILE` 换成一个临时路径——不碰真实的 data/worker.pid，
    也不会被"进程里真有一个 worker 在跑"干扰。"""
    path = tmp_path / "worker.pid"
    monkeypatch.setattr(worker_wake, "_PIDFILE", path)
    return path


def test_write_pidfile_then_wake_worker_signals_this_very_process(pidfile):
    """落盘的 pid 就是调用方自己的 pid 时，`wake_worker()` 应该真的送到——
    这是整条唤醒链路唯一一条端到端的测试：落盘 → 读回 → `os.kill`。"""
    received = []
    original = signal.getsignal(signal.SIGUSR1)
    try:
        signal.signal(signal.SIGUSR1, lambda *_: received.append(True))
        worker_wake.write_pidfile()
        assert pidfile.read_text().strip() == str(os.getpid())

        worker_wake.wake_worker()
        time.sleep(0.05)
        assert received == [True]
    finally:
        signal.signal(signal.SIGUSR1, original)


def test_remove_pidfile_makes_a_later_wake_worker_a_silent_no_op(pidfile):
    """退出时清掉 pidfile 之后，`wake_worker()` 读不到 pid——不抛异常，就是
    什么都不做（和 docstring 说的"送不到就算了"一致）。这是 pidfile 被进程
    复用杀错人那个隐患的主要防线：正常退出的路径上，文件压根不在了。"""
    worker_wake.write_pidfile()
    assert pidfile.exists()

    worker_wake.remove_pidfile()

    assert not pidfile.exists()
    worker_wake.wake_worker()  # 不该抛


def test_wake_worker_with_no_pidfile_at_all_is_a_silent_no_op(pidfile):
    """从来没 `write_pidfile()` 过（比如 worker 还没真正起来）同样不该抛。"""
    assert not pidfile.exists()
    worker_wake.wake_worker()


def test_wake_worker_with_garbage_pidfile_content_is_a_silent_no_op(pidfile):
    """pidfile 存在但内容不是一个整数（比如写入过程中被截断）——`ValueError`
    必须被吞掉，不能把"唤醒"这件锦上添花的事变成一次会炸请求的异常。"""
    pidfile.write_text("not-a-pid\n")
    worker_wake.wake_worker()


def test_the_sweep_closes_merge_jobs_stuck_in_running(db, monkeypatch):
    """合并标签是请求里同步跑的、没有租约，扫租约看不见它——单独收。"""
    monkeypatch.setattr(loop, "INLINE_ABANDONED_SECONDS", -1)
    stuck = create_job(db, account_id=1, kind="tag_grouping_merge")
    transition(db, stuck.id, "running", allowed={"queued": {"running"}})
    other = create_job(db, account_id=1, kind="import")  # 别的同步 kind 照旧不碰
    transition(db, other.id, "running", allowed={"queued": {"running"}})
    db.commit()

    assert loop.sweep_lost_jobs(db) == 1
    assert (get_job(db, stuck.id).status, get_job(db, stuck.id).reason) == ("failed", "abandoned")
    assert get_job(db, other.id).status == "running"


def test_auto_refresh_glue_hands_the_judge_over_only_when_ai_is_configured(monkeypatch):
    """「自动」补元数据：设了 AI 才带裁决函数；没设、或不是 auto，就不带——补元数据不能因为没有 AI 而停。"""
    from types import SimpleNamespace

    from app.worker import registry

    seen = []
    monkeypatch.setattr(registry, "run_bulk_refresh_job", lambda db, job, judge=None: seen.append(judge))
    monkeypatch.setattr(registry, "resolve_ai_profile", lambda db, cid: ("openai_compat", "m", None, "k"))
    monkeypatch.setattr(registry, "make_ai_judge", lambda **kw: "JUDGE")

    def job(source):
        return SimpleNamespace(payload={"source": source}, account_id=1)

    monkeypatch.setattr(registry, "default_ai_profile_id", lambda db, account_id: 7)
    registry._run_bulk_refresh_metadata(None, job("auto"))
    registry._run_bulk_refresh_metadata(None, job("pubmed"))
    monkeypatch.setattr(registry, "default_ai_profile_id", lambda db, account_id: None)
    registry._run_bulk_refresh_metadata(None, job("auto"))
    assert seen == ["JUDGE", None, None]
