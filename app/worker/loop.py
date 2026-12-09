"""worker 的循环：扫掉死掉的租约 → 放到期的定时 → 抢一条 job 跑掉。

这个项目在 2026-10-24 之前**没有任何后台进程**，所有活都在请求里同步跑完
（§10.2）。那条约定没有被推翻——它说的是「真要异步，前提是先有 worker，**不是
在页面层起线程**」。这个模块就是那个 worker，而它是**一个独立进程**
（`python -m app.worker`，由 systemd 看着），不是 web 进程里的一个线程。

## 一次 tick 做三件事，顺序是有讲究的

1. **先扫租约**（`expire_overdue_jobs`）。放在最前面是因为：worker 刚被重启的时候，
   上一条正在跑的 job 还挂在 `running` 上、租约已经过期——不先把它钉成失败，
   它会永远停在那儿，而用户看到的是一个一直"正在处理"的东西。
2. **放到期的定时**（`features.discovery.run_due_intents`）。★ 这条链在
   2026-10-24 之前是**死的**：`caps/schedule` / `domain/schedules` /
   `run_due_intents` 全都写好了，但**没有任何生产调用方**——所以用户在页面上配
   的 ⏰ 从来没有响过。它们各自的 docstring 都写着"谁来定期调是部署/`app/` 层的
   事"，而这里就是那个"谁"。
3. **抢一条 job 跑掉**，一直抢到抢不到为止（见下面那个上限）。

## ★ 抢到之后立刻 commit，再进 handler（§12.2）

`claim_next_job` 是一条 UPDATE，所以抢完手里攥着一个写事务。handler 多半要联网
几秒到几十秒，攥着写锁进去就是 §12.2 那个真实事故：WAL 只能让读不被写挡住，
**写和写还是要排队**，于是 web 进程那边用户点任何要写库的东西都卡住。

所以 `run_one_job` 抢完第一件事就是 `db.commit()`。顺带还有个好处：job 行在它
真正开跑的时候就对页面可见了（而不是跑完才出现）。
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.worker.attachment_job import enqueue_due_syncs
from app.worker.backup_job import enqueue_due_backups
from app.worker.intent_pipeline import enqueue_due_intents
from app.worker.registry import INLINE_JOB_KINDS, Handler, handled_kinds, handler_for
from app.worker.units import supervise
from domain.jobs import (
    TERMINAL_STATUSES,
    JobDTO,
    claim_next_job,
    expire_overdue_jobs,
    fail_abandoned_jobs,
    get_job,
    transition,
)
from infra.config import settings
from infra.db import SessionFactory, bind_library

log = logging.getLogger(__name__)

#: 租约多久算过期 = "超过这么久还挂在 running 上，就认为跑它的那个进程死了"。
#:
#: ★ **它必须比最慢的 handler 的 `timeout_seconds` 宽**，否则一条正常但很慢的
#:   job 会被**自己这个进程**的扫租约那一步标成 `worker_lost`。
#:   现在最慢的是批量 AI 点评（3600 秒），所以这里是 3900。
#:   有测试钉着这条不变式（`test_every_handler_fits_inside_the_lease`）——
#:   加一个慢 handler 的时候它会红，而不是等线上出现"跑着跑着自己失败了"。
#:
#: ★ 代价说清楚：这也意味着 worker 真的崩了的时候，它手上那条 job 会**最多顶
#:   着 65 分钟**显示"正在处理"才被扫掉。治它的正道是**续租**（handler 每跑完
#:   一项就说一句"我还活着"），那样租约就能缩回几分钟、而且和任务总长无关。
#:   round one 没做：那要给 handler 的调用约定加一个"心跳"参数，而 systemd 的
#:   自动重启已经让"worker 崩了"这件事变成分钟级。记在这儿，别忘了它是个缺口。
LEASE_SECONDS = 3900

#: 没活干的时候隔多久再看一眼。调小了是白打数据库，调大了是用户点完按钮要多等。
#: 2 秒的依据：这是用户点「批量 AI 点评」之后到看见"正在跑"之间的延迟上限，而
#: 页面那边本来就是 4 秒一轮在轮询状态（§16.3），比它快一档就够。
IDLE_SLEEP_SECONDS = 2.0

#: 一次 tick 最多连着跑几条，然后一定回到循环顶上。不设上限的话队列很长时永远
#: 走不到"扫租约"和"放定时"那两步——而扫租约正是用来发现自己上一轮死掉的。
MAX_JOBS_PER_TICK = 20

#: 同步 kind（`INLINE_JOB_KINDS`）建出来这么久还没到终态，就认为它没人管了。
INLINE_ABANDONED_SECONDS = 600


def worker_id() -> str:
    """`jobs.worker_id` 那一列装的东西：哪台机器的哪个进程。

    它是**诊断用的**，不是为了"支持多 worker"（理由见 `domain/jobs/README.md`）。
    §12.3 记过一次真实事故：`pkill` 没杀干净，两个 uvicorn 同时跑在一个 SQLite
    上——那种事发生在 worker 上，没有这一列就完全看不出来。
    """
    return f"{socket.gethostname()}:{os.getpid()}"[:64]


class Stopping:
    """SIGTERM / SIGINT 来了就置位，让循环跑完手上这一条再退出。

    systemd 停服务发的是 SIGTERM。不接它的话进程是被硬杀的，手上那条 job 就留在
    `running` 上，要等租约过期（最多 `LEASE_SECONDS`）才会被扫成失败——那段时间
    页面上显示的是"正在处理"，而其实没有任何人在处理。

    也接 `SIGUSR1`：不是停止信号，是"别睡了，有新活儿"——`infra.worker_wake`
    在新 job 落盘之后发这个，`wait()` 立刻醒，不用等到 `IDLE_SLEEP_SECONDS`
    那一轮。和停止用的是同一个 `threading.Event`：`wait()` 只关心"该醒了"，
    至于是因为要停还是因为有活儿，由外层循环的 `while not stopping` 再判一次。
    """

    def __init__(self) -> None:
        self._event = threading.Event()
        self._wake = threading.Event()

    def __bool__(self) -> bool:
        return self._event.is_set()

    def set(self) -> None:
        self._event.set()
        self._wake.set()  # 停止也得让正在睡的 wait() 立刻醒，不然要等满这一轮

    def wait(self, seconds: float) -> None:
        """睡一会儿，但 SIGTERM/SIGUSR1 一来立刻醒。`time.sleep` 做不到这件事。"""
        self._wake.wait(seconds)
        self._wake.clear()

    def install(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: self._on_signal())
        signal.signal(signal.SIGUSR1, lambda *_: self._wake.set())

    def _on_signal(self) -> None:
        if self:
            log.warning("又收到一次停止信号，这次直接退出")
            raise SystemExit(1)
        log.info("收到停止信号，跑完手上这一条就退出")
        self.set()


class HandlerTimeout(Exception):
    """handler 超过了它自己声明的 `timeout_seconds`。"""


@contextmanager
def _time_limit(seconds: int) -> Iterator[None]:
    """给 handler 一个挂钟上限。`seconds <= 0` = 不设限。

    ★ 它**不是万能的**，两条限制必须知道：
    1. 用的是 `SIGALRM`，只有在主线程才装得上。worker 的循环就跑在主线程，所以
       生产路径上成立；测试里如果从别的线程调，这里会退化成不设限（而不是报错
       ——为一个诊断手段把正事搞崩是本末倒置）。
    2. 信号只能打断**可被打断的**调用。卡在一个不响应信号的 C 调用里的 handler
       是叫不醒的，那种情况只能靠 systemd 重启进程，然后由下一轮的扫租约把那条
       job 标成 `worker_lost`——这正是 `leased_until` 存在的理由。
    """
    if seconds <= 0 or not hasattr(signal, "SIGALRM"):
        yield
        return
    if threading.current_thread() is not threading.main_thread():
        log.debug("不在主线程，这一条不设超时")
        yield
        return

    def _fire(*_: object) -> None:
        raise HandlerTimeout(f"handler 超过 {seconds} 秒还没跑完")

    previous = signal.signal(signal.SIGALRM, _fire)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _finish(db: Session, job: JobDTO, status: str, *, reason: str | None, handler: Handler) -> JobDTO:
    """把跑完的 job 收到终态。

    ★ **handler 自己已经收尾了就不要盖掉它**：很多 feature 的函数（`bulk_*` 那
    一类）本来就会把自己的 job 推到 `succeeded`/`failed` 并写一个具体的 `reason`
    ——那个 reason 比我们这里能给的"worker_error"有用得多。所以先读一眼。
    """
    fresh = get_job(db, job.id)
    if fresh.status in TERMINAL_STATUSES:
        return fresh
    return transition(db, job.id, status, reason=reason, allowed=handler.transitions)


def sweep_lost_jobs(db: Session) -> int:
    """把租约过期的、以及没人管了的同步 job 标成失败，返回标了几条。"""
    abandoned = fail_abandoned_jobs(db, kinds=INLINE_JOB_KINDS, older_than_seconds=INLINE_ABANDONED_SECONDS)
    if abandoned:
        log.warning("收掉 %d 条停在 running 的同步 job：%s", len(abandoned), [(r.id, r.kind) for r in abandoned])
    lost = expire_overdue_jobs(db)
    if lost:
        log.warning(
            "有 %d 条 job 的租约过期了，标成 worker_lost：%s",
            len(lost),
            [(row.id, row.kind, row.worker_id) for row in lost],
        )
    db.commit()
    return len(lost) + len(abandoned)


def fire_due_schedules(db: Session) -> int:
    """放到期的定时，返回真排进队列了几个。

    ★ 2026-11-27 起只**排队**，不在这里同步跑完——`enqueue_due_intents`
    自己已经咽掉了 `IntentDisabled`/`NoReadyQuery`/没配 AI 连接（"调度还
    留着但意图/配置后来出了问题"这一类），这里只是纯 DB 操作（建几条
    `queued` 的 job），不联网，但仍然保留 try/except 兜底——万一哪天它
    底下牵出别的查询炸了，不能把整个 tick 带崩。
    """
    db.commit()  # 进下一步之前先放锁（§12.2）
    try:
        jobs = enqueue_due_intents(db) + enqueue_due_backups(db) + enqueue_due_syncs(db)
    except Exception:
        db.rollback()
        log.exception("排到期的定时任务时炸了，这一轮跳过")
        return 0
    if jobs:
        log.info("排了 %d 个到期的定时任务：%s", len(jobs), [job.id for job in jobs])
    db.commit()
    return len(jobs)


def run_one_job(db: Session, *, wid: str, lease_seconds: int = LEASE_SECONDS) -> JobDTO | None:
    """抢一条 job 跑掉。抢不到返回 None。"""
    kinds = handled_kinds()
    if not kinds:
        return None

    job = claim_next_job(db, kinds=kinds, worker_id=wid, lease_seconds=lease_seconds)
    if job is None:
        return None
    # ★★ 这一句 commit 有**两个**独立的理由，少一个都够它单独存在：
    #  ① §12.2：放锁。handler 多半要联网几秒到几十秒，攥着写事务进去就是那次
    #     真实事故——web 进程那边用户点任何要写库的东西都卡住。
    #  ② **让这次抢占活过 handler 的失败。** 下面 except 分支里有 `db.rollback()`，
    #     不先 commit 的话那一下会把"抢占"本身也回滚掉：job 退回 `queued`，
    #     下一轮又被抢到、又炸——一条毒 job 能把 worker 永远占住，而且因为状态
    #     一直是 queued，从外面看像"什么都没发生"。
    #     （2026-10-24 做变异检查时就是这么撞出来的：去掉这一句，两条讲失败处理
    #     的测试跟着一起红。）
    db.commit()
    if job.library_id is not None:
        bind_library(db, job.library_id)       # 分库时任务要动哪个文库由 job 说了算

    handler = handler_for(job.kind)
    assert handler is not None, "claim 只会抢登记过的 kind"
    log.info("接手 job %d（%s）", job.id, job.kind)
    started = time.monotonic()

    try:
        with _time_limit(handler.timeout_seconds):
            handler.run(db, job)
    except HandlerTimeout:
        db.rollback()
        log.error("job %d（%s）超时了", job.id, job.kind)
        done = _finish(db, job, "failed", reason="worker_timeout", handler=handler)
    except Exception:
        db.rollback()
        log.exception("job %d（%s）炸了", job.id, job.kind)
        done = _finish(db, job, "failed", reason="worker_error", handler=handler)
    else:
        done = _finish(db, job, "succeeded", reason=None, handler=handler)
        log.info("job %d（%s）跑完了，用了 %.1f 秒", job.id, job.kind, time.monotonic() - started)
    db.commit()
    return done


@dataclass(frozen=True)
class TickResult:
    lost: int = 0
    scheduled: int = 0
    jobs: int = 0

    @property
    def did_something(self) -> bool:
        return bool(self.lost or self.scheduled or self.jobs)


def tick(db: Session, *, wid: str, stopping: Stopping | None = None) -> TickResult:
    """一轮。三件事的顺序和理由见模块 docstring。"""
    lost = sweep_lost_jobs(db)
    scheduled = fire_due_schedules(db)

    ran = 0
    while ran < MAX_JOBS_PER_TICK:
        if stopping:
            break
        if run_one_job(db, wid=wid) is None:
            break
        ran += 1
    return TickResult(lost=lost, scheduled=scheduled, jobs=ran)


#: 多久核对一次记过账要删的附件文件
CLEANUP_SECONDS = 600


def sweep_deleted_blobs() -> None:
    """真删那些记过账、所有文库都不再用的附件文件。出错只记日志。"""
    from adapters.storage.local_fs import LocalFsBackend  # 延迟 import：适配器可整个拿掉
    from app.shell.blob_cleanup import marks_dir, sweep

    try:
        root = settings().blob_root
        with SessionFactory() as db:
            sweep(db, LocalFsBackend(root=root), marks_dir(root))
    except Exception:
        log.exception("清理已删除的附件文件出错")


def run_forever(*, stopping: Stopping | None = None, idle_seconds: float = IDLE_SLEEP_SECONDS) -> None:
    """常驻循环。systemd 跑的就是它（经 `python -m app.worker`）。

    ★ 每一轮**自己开一个 session**，跑完就关。长命 session 会一直攥着一个连接、
    并且缓存着已经被 web 进程改掉的行（`expire_on_commit=False` 之下尤其明显）。
    """
    # 不能写 `stopping or Stopping()`：没要停时它是假值，会被换掉，信号就传不进来了
    if stopping is None:
        stopping = Stopping()
    wid = worker_id()
    log.info("worker %s 起来了，认得这些 kind：%s", wid, handled_kinds() or "（还没有）")

    if settings().tenancy == "split":
        supervise(stopping, idle_seconds=idle_seconds)       # 每个账号自己的子进程
        log.info("worker %s 退出了", wid)
        return

    next_cleanup = 0.0
    while not stopping:
        if time.monotonic() >= next_cleanup:
            next_cleanup = time.monotonic() + CLEANUP_SECONDS
            sweep_deleted_blobs()
        try:
            with SessionFactory() as db:
                result = tick(db, wid=wid, stopping=stopping)
        except Exception:
            # ★ 循环本身绝不能被一次异常带死：那样表现出来是"队列不动了"，而且
            #   systemd 看到的是进程还活着，不会重启它——最难查的那种故障。
            log.exception("这一轮炸了，歇一会儿再来")
            stopping.wait(idle_seconds)
            continue

        if not result.did_something:
            stopping.wait(idle_seconds)

    log.info("worker %s 退出了", wid)
