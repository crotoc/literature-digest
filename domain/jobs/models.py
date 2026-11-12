"""domain/jobs 的 ORM 模型：所有后台/批量操作的通用追踪表。

只有本模块的 service.py 能 import 这里的东西——外部统一走 contract.py 拿到
的 DTO。`account_id` / `library_id` 跨 domain 引用，刻意不建外键，约定见
`domain/libraries/README.md`「`LibraryMember.account_id` 刻意不是数据库外键」
一节；`parent_job_id` 是同 domain 内部引用（父子 job 关系），仍然是真 FK。
"""

from datetime import UTC, datetime

from sqlalchemy import JSON, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from infra.db import Base


def _utcnow() -> datetime:
    """朴素（无 tzinfo）UTC 时间——原因见 domain/accounts/models.py 同名函数的
    docstring。"""
    return datetime.now(UTC).replace(tzinfo=None)


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id"), index=True)

    account_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK
    library_id: Mapped[int | None] = mapped_column(index=True)  # 同上，且本来就可选

    kind: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True, default="queued")
    reason: Mapped[str | None] = mapped_column(String(64))

    counts_json: Mapped[dict] = mapped_column(JSON, default=dict)
    cursor: Mapped[str | None] = mapped_column(Text)

    # ── worker 要的三列（2026-10-24）────────────────────────────────────
    # 这三列合起来回答的是三个**不同**的问题，所以是三列不是一列：
    #
    #   payload_json  这个工单的参数是什么（worker 靠它重建那次调用）
    #   worker_id     现在是哪个进程在跑它
    #   leased_until  到什么时候还没跑完，就认为跑它的那个进程已经死了
    #
    # ★ `worker_id` 不是为了"支持多 worker"才加的——它是诊断用的。§12.3 记过一次
    #   真实事故：pkill 没杀干净，**两个 uvicorn 同时跑在同一个 SQLite 上**。那种
    #   情况如果发生在 worker 上，没有这一列就完全看不出来（只会看到任务莫名其妙
    #   地被标成 worker_lost）。
    #
    # ★ `leased_until` 刻意**不建索引**：扫它的那条查询是
    #   `status='running' AND leased_until < now`，而 `status` 本来就有索引、
    #   且同时在跑的任务个数是 0~1。为一个永远只筛出个把行的条件建索引是纯负债。
    payload_json: Mapped[dict] = mapped_column(JSON, default=dict)
    worker_id: Mapped[str | None] = mapped_column(String(64))
    leased_until: Mapped[datetime | None] = mapped_column()

    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(insert_default=_utcnow, onupdate=_utcnow)
    started_at: Mapped[datetime | None] = mapped_column()
    finished_at: Mapped[datetime | None] = mapped_column()
