from datetime import timedelta

import pytest

from domain.jobs.models import Job
from domain.jobs.service import (
    DEFAULT_STATUS,
    STATUSES,
    TERMINAL_STATUSES,
    InvalidTransition,
    JobNotFound,
    claim_next_job,
    create_job,
    expire_overdue_jobs,
    get_job,
    list_active_jobs,
    list_child_jobs,
    list_jobs,
    retry_job,
    transition,
    update_counts,
    update_cursor,
)

ACCOUNT = 1
OTHER_ACCOUNT = 2

# 一个最小的转移表，模拟某个 feature 在自己 contract.py 里会声明的东西
SIMPLE_TRANSITIONS = {
    "queued": {"running", "cancelled"},
    "running": {"succeeded", "failed", "cancelled"},
}


def _make_job(db, *, kind="import_ris", **kwargs):
    return create_job(db, account_id=ACCOUNT, kind=kind, **kwargs)


# ── create_job / get_job ──────────────────────────────────────────────────


def test_create_job_defaults(db):
    job = _make_job(db)
    assert job.status == DEFAULT_STATUS
    assert job.reason is None
    assert job.counts == {}
    assert job.cursor is None
    assert job.started_at is None
    assert job.finished_at is None
    assert job.parent_job_id is None
    assert job.library_id is None


def test_create_job_with_library_and_parent(db):
    parent = _make_job(db, kind="batch_tag")
    child = _make_job(db, kind="batch_tag", library_id=7, parent_job_id=parent.id)
    assert child.library_id == 7
    assert child.parent_job_id == parent.id


def test_create_job_with_initial_counts(db):
    job = _make_job(db, counts={"total": 10})
    assert job.counts == {"total": 10}


def test_get_job_missing_raises(db):
    with pytest.raises(JobNotFound):
        get_job(db, 999)


# ── list_jobs ──────────────────────────────────────────────────────────


def test_list_jobs_scoped_to_account(db):
    _make_job(db)
    create_job(db, account_id=OTHER_ACCOUNT, kind="import_ris")

    jobs = list_jobs(db, account_id=ACCOUNT)
    assert len(jobs) == 1


def test_list_jobs_filtered_by_kind(db):
    _make_job(db, kind="import_ris")
    _make_job(db, kind="export_bibtex")

    jobs = list_jobs(db, account_id=ACCOUNT, kind="import_ris")
    assert [j.kind for j in jobs] == ["import_ris"]


def test_list_jobs_without_kind_filter_returns_all(db):
    _make_job(db, kind="import_ris")
    _make_job(db, kind="export_bibtex")

    assert len(list_jobs(db, account_id=ACCOUNT)) == 2


def test_list_jobs_filtered_by_status(db):
    a = _make_job(db)
    _make_job(db)
    transition(db, a.id, "running", allowed=SIMPLE_TRANSITIONS)

    running = list_jobs(db, account_id=ACCOUNT, status="running")
    assert [j.id for j in running] == [a.id]


def test_list_jobs_filtered_by_parent_job_id(db):
    parent = _make_job(db, kind="batch_tag")
    child1 = _make_job(db, kind="batch_tag", parent_job_id=parent.id)
    _make_job(db, kind="batch_tag")  # 没有父 job，不应该混进来

    jobs = list_jobs(db, account_id=ACCOUNT, parent_job_id=parent.id)
    assert [j.id for j in jobs] == [child1.id]


def test_list_jobs_orders_by_created_at_desc(db):
    first = _make_job(db)
    second = _make_job(db)

    jobs = list_jobs(db, account_id=ACCOUNT)
    assert [j.id for j in jobs] == [second.id, first.id]


# ── list_child_jobs ──────────────────────────────────────────────────────


def test_list_child_jobs_orders_ascending(db):
    parent = _make_job(db, kind="fulltext_download")
    child1 = _make_job(db, kind="fulltext_download", parent_job_id=parent.id)
    child2 = _make_job(db, kind="fulltext_download", parent_job_id=parent.id)

    children = list_child_jobs(db, parent.id)
    assert [c.id for c in children] == [child1.id, child2.id]


def test_list_child_jobs_empty_for_leaf_job(db):
    leaf = _make_job(db)
    assert list_child_jobs(db, leaf.id) == []


# ── transition ────────────────────────────────────────────────────────────


def test_transition_queued_to_running_sets_started_at(db):
    job = _make_job(db)
    updated = transition(db, job.id, "running", allowed=SIMPLE_TRANSITIONS)
    assert updated.status == "running"
    assert updated.started_at is not None
    assert updated.finished_at is None


def test_transition_to_terminal_sets_finished_at(db):
    job = _make_job(db)
    transition(db, job.id, "running", allowed=SIMPLE_TRANSITIONS)
    done = transition(db, job.id, "succeeded", allowed=SIMPLE_TRANSITIONS)
    assert done.status in TERMINAL_STATUSES
    assert done.finished_at is not None


def test_transition_stores_reason(db):
    job = _make_job(db)
    transition(db, job.id, "running", allowed=SIMPLE_TRANSITIONS)
    failed = transition(
        db, job.id, "failed", reason="network_timeout", allowed=SIMPLE_TRANSITIONS
    )
    assert failed.reason == "network_timeout"


def test_transition_rejects_disallowed_move(db):
    job = _make_job(db)
    with pytest.raises(InvalidTransition) as exc_info:
        transition(db, job.id, "succeeded", allowed=SIMPLE_TRANSITIONS)
    assert exc_info.value.from_status == "queued"
    assert exc_info.value.to_status == "succeeded"


def test_transition_rejects_move_out_of_terminal_state(db):
    job = _make_job(db)
    transition(db, job.id, "running", allowed=SIMPLE_TRANSITIONS)
    transition(db, job.id, "succeeded", allowed=SIMPLE_TRANSITIONS)
    with pytest.raises(InvalidTransition):
        transition(db, job.id, "running", allowed=SIMPLE_TRANSITIONS)


def test_transition_rejects_unknown_status(db):
    job = _make_job(db)
    with pytest.raises(ValueError):
        transition(db, job.id, "not_a_real_status", allowed=SIMPLE_TRANSITIONS)


def test_transition_missing_job_raises(db):
    with pytest.raises(JobNotFound):
        transition(db, 999, "running", allowed=SIMPLE_TRANSITIONS)


# ── update_counts / update_cursor ────────────────────────────────────────


def test_update_counts_replaces_wholesale(db):
    job = _make_job(db, counts={"total": 10})
    updated = update_counts(db, job.id, {"total": 10, "done": 3})
    assert updated.counts == {"total": 10, "done": 3}


def test_update_counts_missing_job_raises(db):
    with pytest.raises(JobNotFound):
        update_counts(db, 999, {"total": 1})


def test_update_cursor_sets_value(db):
    job = _make_job(db)
    updated = update_cursor(db, job.id, "page_3")
    assert updated.cursor == "page_3"


def test_update_cursor_clears_with_none(db):
    job = _make_job(db)
    update_cursor(db, job.id, "page_3")
    cleared = update_cursor(db, job.id, None)
    assert cleared.cursor is None


# ── retry_job ─────────────────────────────────────────────────────────────


def test_retry_job_creates_new_queued_job(db):
    original = _make_job(db, kind="import_ris", library_id=5)
    transition(db, original.id, "running", allowed=SIMPLE_TRANSITIONS)
    transition(db, original.id, "failed", reason="boom", allowed=SIMPLE_TRANSITIONS)

    retried = retry_job(db, original.id)
    assert retried.id != original.id
    assert retried.status == DEFAULT_STATUS
    assert retried.kind == "import_ris"
    assert retried.library_id == 5
    assert retried.counts == {}


def test_retry_job_does_not_touch_original(db):
    original = _make_job(db)
    transition(db, original.id, "running", allowed=SIMPLE_TRANSITIONS)
    transition(db, original.id, "failed", reason="boom", allowed=SIMPLE_TRANSITIONS)

    retry_job(db, original.id)

    unchanged = get_job(db, original.id)
    assert unchanged.status == "failed"
    assert unchanged.reason == "boom"


def test_retry_job_preserves_parent_job_id(db):
    parent = _make_job(db, kind="batch_tag")
    child = _make_job(db, kind="batch_tag", parent_job_id=parent.id)

    retried = retry_job(db, child.id)
    assert retried.parent_job_id == parent.id


def test_retry_job_missing_raises(db):
    with pytest.raises(JobNotFound):
        retry_job(db, 999)


# ── payload ───────────────────────────────────────────────────────────────


def test_a_fresh_job_has_an_empty_payload(db):
    assert _make_job(db).payload == {}


def test_create_job_keeps_the_payload_it_was_handed(db):
    job = _make_job(db, payload={"work_ids": [3, 4], "style": "apa"})
    assert get_job(db, job.id).payload == {"work_ids": [3, 4], "style": "apa"}


def test_retry_carries_the_payload_over_but_not_the_counts(db):
    """★ payload 是「要干什么」，counts 是「上一次干到哪了」。

    不带 payload 的话重试出来的是一个空工单——worker 捡起它之后会因为缺参数
    直接失败，而在用户眼里那是「重试按钮坏了」。
    """
    first = _make_job(db, payload={"work_ids": [9]})
    update_counts(db, first.id, {"total": 1, "failed": 1})
    transition(db, first.id, "running", allowed=SIMPLE_TRANSITIONS)
    transition(db, first.id, "failed", allowed=SIMPLE_TRANSITIONS)

    again = retry_job(db, first.id)
    assert again.payload == {"work_ids": [9]}
    assert again.counts == {}
    assert again.status == DEFAULT_STATUS


def test_retrying_a_job_that_never_had_a_payload_is_fine(db):
    first = _make_job(db)
    transition(db, first.id, "cancelled", allowed=SIMPLE_TRANSITIONS)
    assert retry_job(db, first.id).payload == {}


# ── claim_next_job ────────────────────────────────────────────────────────


def test_claiming_from_an_empty_queue_gives_nothing(db):
    assert claim_next_job(db, kinds=["import_ris"], worker_id="w1", lease_seconds=60) is None


def test_claiming_marks_the_row_as_mine(db):
    job = _make_job(db, payload={"a": 1})
    claimed = claim_next_job(db, kinds=["import_ris"], worker_id="w1", lease_seconds=60)
    assert claimed is not None
    assert claimed.id == job.id
    assert claimed.status == "running"
    assert claimed.worker_id == "w1"
    assert claimed.leased_until is not None
    assert claimed.started_at is not None
    assert claimed.payload == {"a": 1}


def test_claiming_is_first_in_first_out(db):
    first = _make_job(db)
    second = _make_job(db)
    assert claim_next_job(db, kinds=["import_ris"], worker_id="w1", lease_seconds=60).id == first.id
    assert claim_next_job(db, kinds=["import_ris"], worker_id="w1", lease_seconds=60).id == second.id


def test_a_second_claim_does_not_get_the_same_job(db):
    """抢过的那条不会被再抢一次。

    ★ 说清这条测试**没有**验什么：它跑在一个 session 里、顺序执行，所以压在
    真并发上的那道闸（那条 UPDATE 自带的 `WHERE status = 'queued'`）在这里
    和前面的 SELECT 筛选是冗余的——单 session 里没有任何办法把两者区分开。
    真正的竞态要两个进程压同一个 SQLite 才测得到，那是 worker 上线之后用实跑
    脚本验的事。这里验的是用户看得见的那一半：第二个 worker 拿不到同一条。
    """
    only = _make_job(db)
    mine = claim_next_job(db, kinds=["import_ris"], worker_id="w1", lease_seconds=60)
    theirs = claim_next_job(db, kinds=["import_ris"], worker_id="w2", lease_seconds=60)
    assert mine.id == only.id
    assert theirs is None
    assert get_job(db, only.id).worker_id == "w1"


def test_claiming_only_looks_at_the_kinds_it_was_asked_for(db):
    _make_job(db, kind="something_else")
    assert claim_next_job(db, kinds=["import_ris"], worker_id="w1", lease_seconds=60) is None


def test_claiming_with_no_kinds_at_all_claims_nothing(db):
    job = _make_job(db)
    assert claim_next_job(db, kinds=[], worker_id="w1", lease_seconds=60) is None
    assert get_job(db, job.id).status == DEFAULT_STATUS


def test_claiming_can_never_resurrect_a_finished_job(db):
    """★ 那条 UPDATE 的 `WHERE status = 'queued'` 顺带保证了这件事。"""
    done = _make_job(db)
    transition(db, done.id, "running", allowed=SIMPLE_TRANSITIONS)
    transition(db, done.id, "succeeded", allowed=SIMPLE_TRANSITIONS)
    assert claim_next_job(db, kinds=["import_ris"], worker_id="w1", lease_seconds=60) is None
    assert get_job(db, done.id).status == "succeeded"
    assert get_job(db, done.id).worker_id is None


def test_claiming_does_not_invent_a_reason(db):
    """`reason` 装的是各 feature 自己的阶段短码，抢占这一下不是一个阶段。"""
    _make_job(db)
    assert claim_next_job(db, kinds=["import_ris"], worker_id="w1", lease_seconds=60).reason is None


# ── expire_overdue_jobs ──────────────────────────────────────────────────────


def test_an_expired_lease_becomes_a_visible_failure(db):
    job = _make_job(db)
    claimed = claim_next_job(db, kinds=["import_ris"], worker_id="w1", lease_seconds=60)
    later = claimed.leased_until + timedelta(seconds=1)

    lost = expire_overdue_jobs(db, now=later)
    assert [row.id for row in lost] == [job.id]

    after = get_job(db, job.id)
    assert after.status == "failed"
    assert after.reason == "worker_lost"
    assert after.finished_at is not None
    assert after.worker_id == "w1"  # 是谁丢的要留着，这一列就是为了诊断


def test_a_lease_that_has_not_run_out_is_left_alone(db):
    job = _make_job(db)
    claimed = claim_next_job(db, kinds=["import_ris"], worker_id="w1", lease_seconds=60)
    assert expire_overdue_jobs(db, now=claimed.leased_until - timedelta(seconds=1)) == []
    assert get_job(db, job.id).status == "running"


def test_a_running_job_without_a_lease_is_never_swept(db):
    """★★ 这条是最要紧的一条。

    这个项目里绝大多数 job 是**在请求里同步跑完**的（§10.2），它们走
    `transition(queued → running)`，压根不设 `leased_until`。扫租约的时候要是
    不排除「没有租约」这种行，那些正在跑的同步任务会被从背后标成失败——
    而它们其实好着。

    ★ 这条测试**挡得住什么、挡不住什么**（2026-10-24 真做过变异检查）：
    - 把这段改成在 Python 里比 → `TypeError`，它会红；
    - 单独把那条 `leased_until.is_not(None)` 删掉 → 它**不会**红，因为
      `NULL < now` 在 SQL 里得到 NULL、那些行本来就筛不出来。那一条是写给
      读代码的人看的，不是这条测试在守的东西。
    """
    job = _make_job(db)
    transition(db, job.id, "running", allowed=SIMPLE_TRANSITIONS)
    assert get_job(db, job.id).leased_until is None

    assert expire_overdue_jobs(db, now=job.created_at + timedelta(days=365)) == []
    assert get_job(db, job.id).status == "running"


def test_sweeping_leaves_queued_and_finished_jobs_alone(db):
    waiting = _make_job(db)
    done = _make_job(db)
    transition(db, done.id, "running", allowed=SIMPLE_TRANSITIONS)
    transition(db, done.id, "succeeded", allowed=SIMPLE_TRANSITIONS)

    assert expire_overdue_jobs(db, now=done.created_at + timedelta(days=365)) == []
    assert get_job(db, waiting.id).status == DEFAULT_STATUS
    assert get_job(db, done.id).status == "succeeded"


def test_the_sweep_reason_can_be_overridden(db):
    _make_job(db)
    claimed = claim_next_job(db, kinds=["import_ris"], worker_id="w1", lease_seconds=60)
    lost = expire_overdue_jobs(db, now=claimed.leased_until + timedelta(seconds=1), reason="gone")
    assert lost[0].reason == "gone"


# ── blocked：「在等人动手」（2026-10-30）────────────────────────────────────
#
# 这一节守的是 `blocked` 的三条性质。它加进来是因为 `running` 原来同时回答
# 「worker 在跑」和「停下来等人」，而后者实测在 `running` 上停了 10 天。

_BLOCKING_TRANSITIONS = {
    "queued": {"running"},
    "running": {"blocked", "succeeded", "failed"},
    "blocked": {"running", "failed"},
}


_PATIENCE = 3600


def _blocked_job(db, *, patience=_PATIENCE, **kwargs):
    job = _make_job(db, **kwargs)
    transition(db, job.id, "running", allowed=_BLOCKING_TRANSITIONS)
    return transition(
        db,
        job.id,
        "blocked",
        reason="captcha_required",
        allowed=_BLOCKING_TRANSITIONS,
        patience_seconds=patience,
    )


def test_blocked_is_a_real_status_but_not_a_terminal_one(db):
    """★ 承重：`blocked` 必须是非终态。

    把它写进 `TERMINAL_STATUSES` 的话，一条"在等你点按钮"的 job 会被当成
    "已经跑完"——横幅撤掉、徽章不亮、`list_active_jobs` 查不到它，而球还在
    用户那边。`finished_at` 也会被填上一个它根本没结束的时间。
    """
    assert "blocked" in STATUSES
    assert "blocked" not in TERMINAL_STATUSES

    job = _blocked_job(db)
    assert job.status == "blocked"
    assert job.reason == "captcha_required"
    assert job.finished_at is None, "没结束的任务不许有结束时间"
    assert job.started_at is not None, "它确实开跑过，只是现在停下来等人"


def test_a_blocked_job_still_counts_as_active(db):
    """★★ 承重：`list_active_jobs` 要跟着 `TERMINAL_STATUSES` 自己对，
    不许硬写 `("queued", "running")`。

    硬写的那一版会让**所有**"在等你处理"的任务从界面上静默消失——而那正好是
    用户唯一必须看到的一类任务。
    """
    blocked = _blocked_job(db)
    active_ids = [job.id for job in list_active_jobs(db, account_id=ACCOUNT)]
    assert blocked.id in active_ids


def test_claiming_never_picks_up_a_blocked_job(db):
    """worker 不许把一条在等用户的 job 抢回去重跑。

    现在靠的是 `claim_next_job` 的 `WHERE status = "queued"`，所以这条是**现成
    就对**的；留着它是因为"谁有资格推进这条 job"正是 `blocked` 要回答的问题，
    哪天有人想让 worker 也捡 `blocked`，先得把这条测试删掉。
    """
    blocked = _blocked_job(db)
    assert claim_next_job(
        db, kinds=[blocked.kind], worker_id="w1", lease_seconds=60
    ) is None
    assert get_job(db, blocked.id).status == "blocked"


def test_a_legacy_non_terminal_job_without_a_lease_is_never_swept(db):
    """和 `test_a_running_job_without_a_lease_is_never_swept` 同一条不变式：
    **没有耐心就不碰**。这一条测的是 `blocked`。

    ★ 为什么不走 `transition`：切 `blocked` 现在**必须**带 `patience_seconds`，
      所以"没有租约的 blocked job"再也造不出来了（见
      `test_a_blocked_job_must_say_how_long_it_will_wait`）。但数据库里可以**已经
      有**这种行——那 40 条停了 10 天的 `proxy_test` 就是在"没有耐心"的年代建出来
      的。所以这里直接写行，模拟遗留数据，断言扫描不碰它。
      收这些旧行要另走一次性脚本，不能靠放宽这条不变式（§79.7）。
    """
    job = _make_job(db)
    row = db.get(Job, job.id)
    row.status = "blocked"
    row.leased_until = None
    db.flush()

    assert expire_overdue_jobs(db, now=job.created_at + timedelta(days=365)) == []
    assert get_job(db, job.id).status == "blocked"


# ── ②.b：耐心（`patience_seconds` + `expire_overdue_jobs`）────────────────────


def test_a_blocked_job_must_say_how_long_it_will_wait(db):
    """★★ 承重：切 `blocked` 不给耐心就抛。

    少给一次 = 又造一条永久挂着的 job，而那正是这一轮要治的病。做成"可选参数 +
    默认不设"的话，忘了给和故意不给长得一模一样，而后果要等 10 天才看得见。
    """
    job = _make_job(db)
    transition(db, job.id, "running", allowed=_BLOCKING_TRANSITIONS)
    with pytest.raises(ValueError, match="patience_seconds"):
        transition(db, job.id, "blocked", reason="captcha_required", allowed=_BLOCKING_TRANSITIONS)
    assert get_job(db, job.id).status == "running", "抛了就不许改状态"


def test_a_blocked_job_is_swept_once_its_patience_runs_out(db):
    """耐心用完 → 一个**可见的失败**，reason 说清是哪一种等待没等到。"""
    blocked = _blocked_job(db, patience=600)
    assert get_job(db, blocked.id).leased_until is not None

    assert expire_overdue_jobs(db, now=blocked.created_at - timedelta(days=1)) == []

    swept = expire_overdue_jobs(db, now=blocked.created_at + timedelta(hours=1))
    assert [job.id for job in swept] == [blocked.id]
    done = get_job(db, blocked.id)
    assert done.status == "failed"
    # 没有 worker 领过它 → 是"交出去了没人来"，不是"worker 死了"。
    assert done.reason == "waited_too_long"


def test_the_sweep_says_worker_lost_only_when_a_worker_really_had_it(db):
    """★ 两种 reason 的判据是 `worker_id`，不是状态。

    `worker_id` 只有 `claim_next_job` 会写，所以它问的正是"当初是 worker 领走的，
    还是交给外面了"。两种都写 `worker_lost` 的话，用户在卡片上会看到"后台进程
    中途没了"——而真相是他自己没来点那个按钮。
    """
    claimed = _make_job(db, kind="bulk_assess")
    got = claim_next_job(db, kinds=["bulk_assess"], worker_id="w1", lease_seconds=60)
    assert got is not None and got.id == claimed.id and got.worker_id == "w1"

    handed_over = _blocked_job(db, patience=60)
    assert get_job(db, handed_over.id).worker_id is None

    swept = {job.id: job.reason for job in expire_overdue_jobs(
        db, now=claimed.created_at + timedelta(days=1)
    )}
    assert swept == {claimed.id: "worker_lost", handed_over.id: "waited_too_long"}


def test_a_progress_transition_does_not_wipe_the_worker_lease(db):
    """★★ 承重：不给 `patience_seconds` 的时候**不许动** `leased_until`。

    handler 跑到一半 `transition(running → running)` 报进度是常规动作。要是顺手把
    租约清掉，worker 这时候死了就再也没人扫得到它——那条 job 永远躺在 `running`
    上，正是这一轮要治的病换了个入口又长回来。
    """
    _make_job(db, kind="bulk_assess")
    got = claim_next_job(db, kinds=["bulk_assess"], worker_id="w1", lease_seconds=60)
    assert got is not None
    lease = get_job(db, got.id).leased_until
    assert lease is not None

    transition(db, got.id, "running", reason="halfway", allowed={"running": {"running"}})
    assert get_job(db, got.id).leased_until == lease


def test_leaving_blocked_clears_the_old_deadline(db):
    """★ 离开 `blocked` 而没给新耐心 → 旧截止时间必须清掉。

    那段耐心是**上一段**的（等人点按钮）。人解完之后扩展接着取，带着"等人"的旧
    截止时间会把一条正在干活的 job 从背后标成失败。
    """
    blocked = _blocked_job(db, patience=60)
    assert get_job(db, blocked.id).leased_until is not None

    transition(db, blocked.id, "running", reason="resume_requested", allowed=_BLOCKING_TRANSITIONS)
    assert get_job(db, blocked.id).leased_until is None
    assert expire_overdue_jobs(db, now=blocked.created_at + timedelta(days=365)) == []


def test_a_terminal_transition_refuses_a_patience(db):
    """终态不需要耐心：没人再等它了。给了就是调用方搞错了，别默默吞掉。"""
    job = _make_job(db)
    transition(db, job.id, "running", allowed=_BLOCKING_TRANSITIONS)
    with pytest.raises(ValueError, match="不需要耐心"):
        transition(
            db, job.id, "succeeded", allowed=_BLOCKING_TRANSITIONS, patience_seconds=60
        )
