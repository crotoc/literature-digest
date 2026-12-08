"""domain/jobs 的业务逻辑：所有后台/批量操作的通用追踪。

本模块刻意不认识任何具体业务含义——不知道 "import_ris" 和 "fulltext_download"
有什么区别，`kind` 只是一个调用方自定义的字符串标签用来过滤/展示。状态转移的
合法性也不由本模块硬编码：`transition()` 接收调用方传入的转移表 `allowed`，
各 feature 在自己的 contract.py 里声明"我这种 job 允许从哪个状态走到哪个状态"，
本模块只负责照着这张表校验、不负责知道表里有什么。这是吸取旧 `fulltext/states.py`
教训后的设计——旧代码把 `status` 字段同时当状态机状态和错误消息用（比如
`"waiting_browser"` 这个值既表示"卡在这一步"又被直接显示给用户当错误文案），
这里拆成 `status`（粗粒度、有限集合、本模块定义）+ `reason`（细粒度、调用方
定义的字符串，本模块只存不解释）两个独立字段。

本模块的函数全部接收调用方传入的 `Session`，自己不建 session、不 commit、
不 rollback——约定见 domain/accounts/service.py 的同一段说明。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from domain.jobs.models import Job, _utcnow
from infra.errors import Conflict, NotFound

_UNSET = object()

# `status` 回答的问题是「**谁在推进这条 job**」：
#
#   queued     等一个 worker 来捡
#   running    有人/有进程正在推它（worker handler 里，或者同步在请求里）
#   blocked    **在等人动手**，谁都没在推它
#   三个终态   不会再有进展了
#
# ★ `blocked` 是 2026-10-30 加的，因为 `running` 原来同时回答两个问题：
#   「worker 在跑」和「停下来等人解人机验证」。后者会在 `running` 上停好几天
#   （实测 40 条 `proxy_test` 停了 10 天），而从外面看它和「正在跑」一模一样。
#   加这个值**不需要迁移**：`jobs.status` 是 `String(32)`，有索引，无 check 约束。
#
# ★ 它刻意**不**表示「服务端不再推进它，在等外部（扩展或人）」那个更宽的意思。
#   那个定义会把 fulltext 几乎所有中间态都改名，而「停好几天」这个病的药是
#   截止时间（见 `expire_overdue_jobs`），不是再分一个状态。
#   判据：`blocked` ⟺ 球在用户那边，界面上该出一个按钮等他点。
STATUSES = frozenset({"queued", "running", "blocked", "succeeded", "failed", "cancelled"})
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
DEFAULT_STATUS = "queued"


# ── 异常 ─────────────────────────────────────────────────────────────────


class JobNotFound(NotFound):
    code = "job_not_found"


class InvalidTransition(Conflict):
    """按调用方传入的转移表，当前状态不允许走到目标状态。"""

    code = "invalid_job_transition"

    def __init__(self, message: str, *, from_status: str, to_status: str) -> None:
        super().__init__(message, code=self.code)
        self.from_status = from_status
        self.to_status = to_status


# ── DTO ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class JobDTO:
    id: int
    parent_job_id: int | None
    account_id: int
    library_id: int | None
    kind: str
    status: str
    reason: str | None
    counts: dict
    cursor: str | None
    payload: dict
    worker_id: str | None
    leased_until: datetime | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


def _job_dto(row: Job) -> JobDTO:
    return JobDTO(
        id=row.id,
        parent_job_id=row.parent_job_id,
        account_id=row.account_id,
        library_id=row.library_id,
        kind=row.kind,
        status=row.status,
        reason=row.reason,
        counts=row.counts_json,
        cursor=row.cursor,
        payload=row.payload_json,
        worker_id=row.worker_id,
        leased_until=row.leased_until,
        created_at=row.created_at,
        updated_at=row.updated_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


def _get_job_row(db: Session, job_id: int) -> Job:
    row = db.get(Job, job_id)
    if row is None:
        raise JobNotFound(f"job {job_id} 不存在")
    return row


# ── 创建/查询 ────────────────────────────────────────────────────────────


def create_job(
    db: Session,
    *,
    account_id: int,
    kind: str,
    library_id: int | None = None,
    parent_job_id: int | None = None,
    counts: dict | None = None,
    payload: dict | None = None,
) -> JobDTO:
    """`payload` 是"这个工单的参数"——只有打算交给 worker 异步执行的 job 才需要
    填它（worker 靠它重建那次调用）。同步跑完的 job 不用填：参数就在调用方的
    局部变量里，没有第二个人需要读。

    本模块**不解释** payload 里有什么，和它不解释 `kind` 是同一条边界。谁放进去
    的谁负责读得回来；而"哪个 kind 的 payload 长什么样"属于那个 kind 的 handler
    自己的知识（见 `app/worker/registry.py`）。
    """
    row = Job(
        account_id=account_id,
        kind=kind,
        library_id=library_id,
        parent_job_id=parent_job_id,
        status=DEFAULT_STATUS,
        counts_json=dict(counts) if counts else {},
        payload_json=dict(payload) if payload else {},
    )
    db.add(row)
    db.flush()
    return _job_dto(row)


def get_job(db: Session, job_id: int) -> JobDTO:
    return _job_dto(_get_job_row(db, job_id))


def list_jobs(
    db: Session,
    *,
    account_id: int,
    kind: str | None = _UNSET,
    status: str | None = _UNSET,
    parent_job_id: int | None = _UNSET,
) -> list[JobDTO]:
    stmt = select(Job).where(Job.account_id == account_id)
    if kind is not _UNSET:
        stmt = stmt.where(Job.kind == kind)
    if status is not _UNSET:
        stmt = stmt.where(Job.status == status)
    if parent_job_id is not _UNSET:
        stmt = stmt.where(Job.parent_job_id == parent_job_id)
    stmt = stmt.order_by(Job.created_at.desc())
    return [_job_dto(row) for row in db.scalars(stmt)]


def list_active_jobs(db: Session, *, account_id: int) -> list[JobDTO]:
    """这个账号**还没跑完**的后台任务，老的在前面。

    ★ 这是「有什么事还在后台跑」唯一的住处。在它之前，每迁一条同步 I/O 进
    worker 就欠一个新的轮询接口（批量点评有 `/ai-review/progress`、按模板改名
    有 `/settings/…/rename-progress`、补元数据那条干脆没有，所以它的提示语
    刻意不敢承诺"这一页会自己刷进度"）。那是**同一个问题几个住处**：加一个
    kind 要改的地方和这个问题本身没关系。

    **按账号查，不按库。** 「我点的那件事跑完了吗」是按人问的，不是按库问的：
    在 A 库点了批量取全文、切到 B 库去看别的，那条任务仍然是他的任务，仍然该
    告诉他跑完了。而且按模板改名那条 job **压根没有 library_id**
    （`features/uploading.enqueue_rename_to_template` 是全账号的），按库过滤
    的话它会从所有库的页面上一起消失。

    ★ 按 status 逐个查（都走索引），不是把这个账号的全部 job 历史捞回来再
    过滤——一个用过几个月的账号那一堆已经跑完的 job 没有任何人要看。
    形状照 `features/ai_enrichment.pending_bulk_reviews`。

    「跑完了没」这个判断用的是 `TERMINAL_STATUSES`，和 `transition` 用的是
    **同一个**集合。各写一份的话（比如这里硬写 `("queued", "running")`），
    哪天加一种非终态状态，这个接口会把它当成"已经跑完"而一个字都不说。
    ★ **这件事 2026-10-30 真发生了**：加 `blocked` 的那次，这里一行没改就跟着
    对了。硬写两个值的版本会让所有"在等你处理"的任务从界面上静默消失。
    """
    active = [status for status in STATUSES if status not in TERMINAL_STATUSES]
    jobs: list[JobDTO] = []
    for status in sorted(active):
        jobs.extend(list_jobs(db, account_id=account_id, status=status))
    # `id` 当次键：同一微秒里建出来的两条 job 光靠时间戳分不出先后。
    jobs.sort(key=lambda job: (job.created_at, job.id))
    return jobs


def list_child_jobs(db: Session, parent_job_id: int) -> list[JobDTO]:
    """按创建顺序（而非默认的 created_at desc）返回子 job——子 job 通常代表
    批量操作里的一串待处理项，调用方更关心处理顺序而不是最新的在前面。"""
    stmt = (
        select(Job).where(Job.parent_job_id == parent_job_id).order_by(Job.created_at.asc())
    )
    return [_job_dto(row) for row in db.scalars(stmt)]


# ── 状态机 ───────────────────────────────────────────────────────────────


def transition(
    db: Session,
    job_id: int,
    to_status: str,
    *,
    reason: str | None = None,
    allowed: dict[str, set[str]],
    patience_seconds: int | None = None,
    now: datetime | None = None,
) -> JobDTO:
    """把 job 从当前状态切到 `to_status`。

    `allowed` 是调用方（某个 feature）自己声明的转移表：
    `{"queued": {"running", "cancelled"}, "running": {"succeeded", "failed"}}`。
    本模块不内置任何具体 kind 的转移规则，只负责照着调用方给的表校验这一次
    切换是否合法——这样 `domain/jobs` 永远不需要认识任何具体 kind。

    ## `patience_seconds`：「我自己不再推进它，最多等这么久」（2026-10-30）

    一条规则：**交出去的那一刻必须说出最多等多久。**说了就在 `leased_until` 上
    留一个截止时间，`expire_overdue_jobs` 到点把它钉成一个**可见的失败**。

    三个字段各答一问，没有重叠：

      status        谁在推进它
      leased_until  我最多等多久（NULL = 我自己在同步跑，没人需要等）
      worker_id     是哪个 worker 领的（只有 `claim_next_job` 写）

    ★ **切到 `blocked` 时它是必填的。**少给一次就又造了一条永久挂着的 job，而那
      正是加 `blocked` 这一轮要治的病（实测 40 条 `proxy_test` 停了 10 天）。
      "`blocked` 必须带截止时间"和"`running` 写 `started_at`"是同一类知识，所以
      住在这里不算越界。

    ★ **不给的时候刻意不动 `leased_until`**，只有一个例外：**离开 `blocked`**。
      不动是因为 worker 的租约是 `claim_next_job` 设的，而 handler 跑到一半
      `transition(running → running)` 报进度是常规动作——顺手清掉租约，worker 要是
      这时候死了就再也没人扫得到它。
      离开 `blocked` 要清掉，是因为那段耐心是**上一段**的：人解完验证码之后扩展
      接着取，带着"等人"的旧截止时间会把一条正在干活的 job 从背后标成失败。
    """
    if to_status not in STATUSES:
        raise ValueError(f"未知状态：{to_status!r}，必须是 {sorted(STATUSES)} 之一")
    if to_status == "blocked" and patience_seconds is None:
        raise ValueError(
            f"job {job_id} 切到 blocked 必须给 patience_seconds——"
            "不说最多等多久，就又造了一条永久挂着的任务"
        )
    if patience_seconds is not None and to_status in TERMINAL_STATUSES:
        raise ValueError(f"job {job_id} 已经是终态 {to_status!r} 了，没人再等它，不需要耐心")

    row = _get_job_row(db, job_id)
    current = row.status
    if to_status not in allowed.get(current, set()):
        raise InvalidTransition(
            f"job {job_id} 不能从 {current!r} 切到 {to_status!r}",
            from_status=current,
            to_status=to_status,
        )

    moment = now or _utcnow()
    row.status = to_status
    row.reason = reason
    if patience_seconds is not None:
        row.leased_until = moment + timedelta(seconds=patience_seconds)
    elif current == "blocked":
        row.leased_until = None
    if to_status == "running" and row.started_at is None:
        row.started_at = moment
    if to_status in TERMINAL_STATUSES:
        row.finished_at = moment
    db.flush()
    return _job_dto(row)


def update_counts(db: Session, job_id: int, counts: dict) -> JobDTO:
    """整体替换 `counts_json`（不是合并）——调用方每次上报完整的计数快照，
    比如 `{"total": 100, "done": 80, "skipped": 5, "failed": 15}`。"""
    row = _get_job_row(db, job_id)
    row.counts_json = dict(counts)
    db.flush()
    return _job_dto(row)


def update_payload(db: Session, job_id: int, payload: dict) -> JobDTO:
    """整体替换参数。给「参数里有只该用一次的东西」的 handler 用：读走后抹掉。"""
    row = _get_job_row(db, job_id)
    row.payload_json = dict(payload)
    db.flush()
    return _job_dto(row)


def update_cursor(db: Session, job_id: int, cursor: str | None) -> JobDTO:
    row = _get_job_row(db, job_id)
    row.cursor = cursor
    db.flush()
    return _job_dto(row)


def retry_job(db: Session, job_id: int) -> JobDTO:
    """重试 = 新建一个从 `queued` 起的 job，不倒退已有 job 的状态。旧 job 原样
    保留在它最终落到的终态上，作为这一次尝试失败的历史记录。

    ★ `payload` 要跟着复制过来，`counts` 不复制：前者是"要干什么"（重试干的是
    同一件事，不带就是新建了一个空工单——而且 worker 捡起它之后会因为缺参数直接
    失败，看起来像"重试按钮坏了"），后者是"上一次干到哪了"（属于那一次尝试的
    历史，不该污染新的这次）。
    """
    old = _get_job_row(db, job_id)
    new_row = Job(
        account_id=old.account_id,
        kind=old.kind,
        library_id=old.library_id,
        parent_job_id=old.parent_job_id,
        status=DEFAULT_STATUS,
        counts_json={},
        payload_json=dict(old.payload_json or {}),
    )
    db.add(new_row)
    db.flush()
    return _job_dto(new_row)


# ── worker 原语（2026-10-24）─────────────────────────────────────────────
#
# 这两个函数住在 domain/jobs 而不是 app/worker，判据是**不变式归谁**：
# "两个 worker 不可能抢到同一行"只有拥有这张表的 SQL 的那一层能保证，而
# app/ 这一层按架构约定不写 SQL。留在 app/worker 的是另一半：轮询节奏、
# kind→handler 的派发表、进程怎么起怎么停——那些是装配/部署的决定。
# （README 的刻意裁剪表里原来那条"谁去抢一个 queued job 执行不是这张表的
# 职责"，说的是 worker 池和并发策略，2026-10-24 按这个分界重写了。）


def claim_next_job(
    db: Session,
    *,
    kinds: list[str] | tuple[str, ...],
    worker_id: str,
    lease_seconds: int,
    now: datetime | None = None,
) -> JobDTO | None:
    """抢一个 `queued` 的 job 来跑，抢不到返回 None。先进先出。

    ★ **原子性来自那条 UPDATE 自己的 `status == "queued"` 条件**，不是来自
    "只发了一条语句"。两个 worker 同时挑中同一行时，先到的那条 UPDATE 把
    status 改掉，后到的那条 `rowcount` 就是 0——于是它看到的是"没抢到"，返回
    None，由循环下一轮再来。所以这里刻意**不**做"先读一下还是不是 queued 再
    写"（那才是真有窗口的写法）。

    ★ 这是**除 `transition()` 之外唯一**改写 `status` 的地方，是刻意的例外：
    占座和改状态必须在同一条语句里完成，拆成两步就又有窗口了。它走的是
    `queued → running` 这条边，而那条边在每个 feature 声明的转移表里都合法
    （`{"queued": {"running"}, ...}`），所以没有绕过任何人的状态机；又因为
    `WHERE status = "queued"`，它**不可能**让一个已经终态的 job 复活。

    `reason` 刻意不动：那一列装的是各 feature 自己的阶段短码（§10.2），抢占
    这一下不是一个阶段。
    """
    if not kinds:
        return None
    moment = now or _utcnow()

    picked = db.scalar(
        select(Job.id)
        .where(Job.status == "queued", Job.kind.in_(list(kinds)))
        .order_by(Job.created_at.asc(), Job.id.asc())
        .limit(1)
    )
    if picked is None:
        return None

    result = db.execute(
        update(Job)
        .where(Job.id == picked, Job.status == "queued")
        .values(
            status="running",
            worker_id=worker_id,
            leased_until=moment + timedelta(seconds=lease_seconds),
            started_at=moment,
        )
        .execution_options(synchronize_session="fetch")
    )
    if result.rowcount != 1:
        return None

    db.flush()
    # 按 id 取回，不是按 (worker_id, status) 反查——同一个 worker 万一同时握着
    # 两条 job，那种反查会挑错行。
    return _job_dto(_get_job_row(db, picked))


#: 耐心用完之后那条 job 上留的 reason。两种，分得开才查得清：
#:   worker_lost       有 worker 领过它（`worker_id` 非空），领完死了
#:   waited_too_long   交给外面了（扩展、或者人），没人来
REASON_WORKER_LOST = "worker_lost"
REASON_WAITED_TOO_LONG = "waited_too_long"


def expire_overdue_jobs(
    db: Session, *, now: datetime | None = None, reason: str | None = None
) -> list[JobDTO]:
    """把**耐心用完**的非终态 job 标成 failed，返回被标的那些。

    ★ 2026-10-30 从 `expire_overdue_jobs` 改名并扩了范围。原来只扫 `running`，而
      「停下来等人」现在是 `blocked`（§79）；而且 `"lost"` 这个词只对"worker 没了"
      成立，对"用户没来"是假话。

    谁会被扫到：**任何非终态、且 `leased_until` 已经过去**的 job。耐心是在
    `transition(..., patience_seconds=...)` 那一刻说出来的（切 `blocked` 时必填）。

    ★ **刻意不自动重排**（不是 `running → queued`）。两个理由：
    ① 重排一个跑了一半的批量任务需要"这个 handler 重跑安不安全"这种**按 kind
       才知道**的知识，而这一层不认识任何 kind；
    ② 这个模块已经定了重试的哲学——`retry_job()` 的 docstring：「重试 = 新建一个
       从 queued 起的 job，**不倒退已有 job 的状态**」。倒退会把"这次尝试死了"
       这个事实擦掉，而那正是用户要看见的东西。
    所以这里只负责把它钉成一个**可见的失败**，重试交给已有的 `retry_job()`。

    `reason` 不给的时候**按行判**：`worker_id` 非空 → `worker_lost`，否则
    `waited_too_long`。`worker_id` 只有 `claim_next_job` 会写（已核实），所以这个
    判据问的就是"当初是 worker 领走的，还是交给外面了"。

    状态仍然只由 `transition` 改（`claim_next_job` 是唯一的例外，理由见它自己的
    docstring）；转移表按**非终态集合**现算，不枚举——和 `list_active_jobs` 同一条
    纪律，加一种非终态状态时这里不改也对。
    """
    moment = now or _utcnow()
    # ★ `is_not(None)` 这一条**在 SQL 里是冗余的**（`NULL < now` 得到 NULL，
    #   那些行本来就筛不出来），留着是为了把意图说出声：**没有耐心的一律不碰**。
    #   没有租约的 `running` job 就是**在请求里同步跑着**的那些（§10.2，全站绝大
    #   多数 job 都是），它们好着，绝不能被从背后标成失败。
    #   这件事**不能靠 NULL 语义默默兜着**——把这段改成在 Python 里比
    #   （`if row.leased_until < moment`）就会 `TypeError`，而那正是
    #   test_a_running_job_without_a_lease_is_never_swept 和
    #   test_a_blocked_job_without_a_lease_is_never_swept 挡着的改法。
    allowed = {status: {"failed"} for status in STATUSES if status not in TERMINAL_STATUSES}
    rows = db.scalars(
        select(Job).where(
            Job.status.not_in(tuple(TERMINAL_STATUSES)),
            Job.leased_until.is_not(None),
            Job.leased_until < moment,
        )
    ).all()
    return [
        transition(
            db,
            row.id,
            "failed",
            reason=reason
            or (REASON_WORKER_LOST if row.worker_id else REASON_WAITED_TOO_LONG),
            allowed=allowed,
            now=moment,
        )
        for row in rows
    ]


#: 本该在一个事务里走完、却停在 `running` 上的 job 被收掉时留的 reason。
REASON_ABANDONED = "abandoned"


def fail_abandoned_jobs(
    db: Session,
    *,
    kinds: list[str] | tuple[str, ...],
    older_than_seconds: int,
    now: datetime | None = None,
) -> list[JobDTO]:
    """把停在 `running` 上、**没有租约**、开始得够久的指定 kind 标成 failed。

    `expire_overdue_jobs` 刻意不碰没有租约的 job（它们可能正在请求里同步跑）。
    但有些 kind 从建出来到终态本来就在**同一个事务**里——它们能以 `running` 被
    别人看见，本身就说明那次执行已经没了。哪些 kind 是这样由调用方说，本模块
    照旧不认识任何 kind。
    """
    moment = now or _utcnow()
    rows = db.scalars(
        select(Job).where(
            Job.kind.in_(list(kinds)),
            Job.status == "running",
            Job.leased_until.is_(None),
            Job.created_at < moment - timedelta(seconds=older_than_seconds),
        )
    ).all()
    return [
        transition(
            db, row.id, "failed", reason=REASON_ABANDONED,
            allowed={"running": {"failed"}}, now=moment,
        )
        for row in rows
    ]
