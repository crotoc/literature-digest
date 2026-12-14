"""分库布局下的 worker：**每个账号一个自己的子进程**。

主进程只当调度：看哪些账号有活（排队的任务 / 到点的定时），给每个这样的账号起一个子进程；
子进程只绑自己那个账号库，把活干完就退。账号之间并行，一个账号的任务再慢、再炸也不挡别人。
用进程而不是线程：任务超时靠 `SIGALRM`，只在进程主线程装得上。
"""

from __future__ import annotations

import logging
import multiprocessing
from datetime import datetime

from domain.accounts import list_account_ids
from domain.jobs import list_jobs
from domain.schedules import list_due_schedules
from infra import db as infra_db
from infra import logging as app_logging
from infra.config import settings

log = logging.getLogger(__name__)

#: 同时跑着的账号子进程上限
MAX_UNITS = 4
#: 就算没人叫、也没看到活，隔这么久仍让每个账号的单元走一轮（扫超时/丢失的任务）
SWEEP_SECONDS = 300.0


def has_work(session, account_id: int, *, now: datetime | None = None) -> bool:
    """这个账号现在有没有要跑的东西。"""
    infra_db.bind_account(session, account_id)
    if list_jobs(session, account_id=account_id, status="queued"):
        return True
    # 不自己造时间：库里的时间不带时区，用 list_due_schedules 的默认值
    return bool(list_due_schedules(session, as_of=now))


def accounts_to_run(*, everyone: bool = False) -> list[int]:
    with infra_db.SessionFactory() as session:
        ids = list_account_ids(session)
        return ids if everyone else [i for i in ids if has_work(session, i)]


def drain_account(account_id: int, *, wid: str, stopping=None) -> int:
    """把这个账号现有的活干完（任务 + 到点的定时 + 扫丢失任务），返回跑了几条。"""
    from app.worker.loop import tick  # 避免和 loop 互相 import

    ran = 0
    while not stopping:
        with infra_db.SessionFactory() as session:
            infra_db.bind_account(session, account_id)
            result = tick(session, wid=wid, stopping=stopping)
        ran += result.jobs
        if not result.did_something:
            break
    return ran


def _unit_main(account_id: int) -> None:
    """子进程入口。"""
    from app.worker.loop import Stopping, worker_id

    config = settings()
    app_logging.configure(
        config.log_level, config.log_file, max_bytes=config.log_max_mb * 1024 * 1024,
        backups=config.log_backups, levels=config.log_levels)
    stopping = Stopping()
    stopping.install()
    drain_account(account_id, wid=worker_id(), stopping=stopping)


class Units:
    """正在跑的账号子进程。`start` 可注入（测试里不真起进程）。"""

    def __init__(self, start=None, *, limit: int = MAX_UNITS) -> None:
        self._start = start or self._spawn
        self._limit = limit
        self.running: dict[int, object] = {}

    @staticmethod
    def _spawn(account_id: int):
        process = multiprocessing.get_context("spawn").Process(
            target=_unit_main, args=(account_id,), name=f"ld-worker-account-{account_id}")
        process.start()
        return process

    def launch(self, account_ids: list[int]) -> list[int]:
        """给还没有子进程的账号起一个，受上限约束；返回这次起了哪些。"""
        self.running = {a: p for a, p in self.running.items() if p.is_alive()}
        started = []
        for account_id in account_ids:
            if len(self.running) >= self._limit:
                break
            if account_id not in self.running:
                self.running[account_id] = self._start(account_id)
                started.append(account_id)
        return started

    def stop(self, timeout: float = 30.0) -> None:
        for process in self.running.values():
            process.terminate()               # SIGTERM：跑完手上这一条就退
        for process in self.running.values():
            process.join(timeout)


def supervise(stopping, *, idle_seconds: float, units: Units | None = None) -> None:
    from app.worker.loop import (  # 避免和 loop 互相 import
        CLEANUP_SECONDS,
        LOG_PRUNE_SECONDS,
        prune_old_logs,
        sweep_deleted_blobs,
    )

    units = units or Units()
    next_sweep = next_cleanup = next_log_prune = 0.0
    import time

    while not stopping:
        if time.monotonic() >= next_cleanup:
            next_cleanup = time.monotonic() + CLEANUP_SECONDS
            sweep_deleted_blobs()
        if time.monotonic() >= next_log_prune:
            next_log_prune = time.monotonic() + LOG_PRUNE_SECONDS
            prune_old_logs()
        try:
            everyone = time.monotonic() >= next_sweep
            if everyone:
                next_sweep = time.monotonic() + SWEEP_SECONDS
            units.launch(accounts_to_run(everyone=everyone))
        except Exception:
            log.exception("调度账号单元出错")
        stopping.wait(idle_seconds)
    units.stop()
