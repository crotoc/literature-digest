"""domain/shares 的 ORM 模型：一条公开分享链接 + 它覆盖了哪几篇文献。

只有本模块的 service.py 能 import 这里的东西。跨 domain 的引用
（`library_id`、`account_id`、`ShareWork.work_id`）刻意不建数据库外键，
约定见 `domain/libraries/README.md`「`LibraryMember.account_id` 刻意不是
数据库外键」一节；`ShareWork.share_id` 在本模块内部，是真 FK。

**令牌不入库，入库的是哈希。** 和 `domain/accounts` 的 api_token、密码重置
令牌同一个形状（都走 `caps/authn`）：明文只在生成那一下交给用户一次，之后
谁也拿不回来。于是"再看一眼那条链接"这件事做不到——这是刻意的，见
README 的「为什么不能把已经发出去的链接再显示一遍」。
"""

from datetime import UTC, datetime

from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from infra.db import Base


def _utcnow() -> datetime:
    """朴素（无 tzinfo）UTC 时间——原因见 domain/accounts/models.py 同名函数的
    docstring。"""
    return datetime.now(UTC).replace(tzinfo=None)


class Share(Base):
    __tablename__ = "shares"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK
    account_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK

    #: 明文令牌的前 12 个字符，用来定位行；真正的校验靠 `token_hash`。
    #: 这一列必须有索引：公开页每次被访问都要按它查一次。
    token_prefix: Mapped[str] = mapped_column(String(32), index=True)
    token_hash: Mapped[str] = mapped_column(String(128))

    #: 两个权限开关。默认值照 Paperpile 实测（2026-10-20）：附件默认给，
    #: 笔记默认不给——笔记比书目数据私密得多，默认泄露出去是最糟的默认值。
    include_files: Mapped[bool] = mapped_column(default=True, server_default="1")
    include_notes: Mapped[bool] = mapped_column(default=False, server_default="0")

    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)
    #: 撤销是**软**的：行留着，这样"这条链接什么时候被谁撤的"还查得到，
    #: 而且已经发出去的链接再被点开时我们能确定它曾经存在过（虽然对外
    #: 一律回 404，不区分"没有过"和"撤了"）。
    revoked_at: Mapped[datetime | None] = mapped_column(default=None)


class ShareWork(Base):
    __tablename__ = "share_works"
    __table_args__ = (UniqueConstraint("share_id", "work_id", name="uq_share_work"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    share_id: Mapped[int] = mapped_column(ForeignKey("shares.id"), index=True)
    work_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用（domain.works），刻意不建 FK
