"""domain/backups 的 ORM 模型：备份记录（每次导出/备份一条）。

记录的是「有这么一份备份」：什么时候、导了什么、多大、存在哪、怎么下载，以及它的**口令**
（用实例密钥另行加密；用户自带口令时不存，`passphrase_ciphertext` 为空）。
查看口令要重新验证登录密码，连续输错会锁一段时间，这些状态也记在这里。
备份文件本身不在库里（本地目录或远端存储），这里只存位置。
"""

from datetime import UTC, datetime

from sqlalchemy import JSON, Boolean, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from infra.db import Base


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class BackupRecord(Base):
    __tablename__ = "backup_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(index=True)    # 跨 domain 引用，刻意不建 FK
    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)

    filename: Mapped[str] = mapped_column(String(200))
    size_bytes: Mapped[int] = mapped_column(default=0)
    storage: Mapped[str] = mapped_column(String(16), default="local")     # "local" | "remote"
    location: Mapped[str] = mapped_column(String(500))     # local：data/backups 下的相对路径；remote：远端路径
    storage_ref: Mapped[int | None] = mapped_column(nullable=True)        # remote：存储目标（连接）的 id
    tiers: Mapped[str] = mapped_column(String(64), default="")            # "settings,library,files"
    include_secrets: Mapped[bool] = mapped_column(Boolean, default=False)
    summary_json: Mapped[dict] = mapped_column(JSON, default=dict)        # 各表行数、文件数等，给人看

    passphrase_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    passphrase_viewed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    reveal_failures: Mapped[int] = mapped_column(default=0)
    reveal_locked_until: Mapped[datetime | None] = mapped_column(nullable=True)

    download_count: Mapped[int] = mapped_column(default=0)
    last_downloaded_at: Mapped[datetime | None] = mapped_column(nullable=True)
