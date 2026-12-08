"""备份记录的增删查，和「查看口令」的限速/审计。

本模块不验证登录密码（那是 `domain/accounts` 的事，调用方在 app 层组合），不碰备份文件字节。
口令只以密文进出：写入时由调用方给已加密的 `passphrase_ciphertext`，读出时本模块用给定密钥解开。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from caps.secrets import decrypt
from domain.backups.models import BackupRecord
from infra.errors import NotFound

MAX_REVEAL_FAILURES = 5
REVEAL_LOCK = timedelta(minutes=15)


class BackupNotFound(NotFound):
    """记录不存在，或不属于这个账号。"""


class RevealLocked(Exception):
    """口令查看被锁（连续输错登录密码太多次）。`until` 是解锁时间（UTC，朴素）。"""

    def __init__(self, until: datetime) -> None:
        super().__init__("输错次数太多，暂时锁定")
        self.until = until


@dataclass(frozen=True)
class BackupDTO:
    id: int
    account_id: int
    created_at: datetime
    filename: str
    size_bytes: int
    storage: str
    location: str
    storage_ref: int | None
    tiers: list[str]
    include_secrets: bool
    summary: dict
    has_stored_passphrase: bool
    passphrase_viewed_at: datetime | None
    download_count: int
    last_downloaded_at: datetime | None


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _dto(row: BackupRecord) -> BackupDTO:
    return BackupDTO(
        row.id, row.account_id, row.created_at, row.filename, row.size_bytes, row.storage, row.location,
        row.storage_ref, [t for t in row.tiers.split(",") if t], row.include_secrets, row.summary_json or {},
        row.passphrase_ciphertext is not None, row.passphrase_viewed_at, row.download_count,
        row.last_downloaded_at)


def _own(db: Session, account_id: int, record_id: int) -> BackupRecord:
    row = db.get(BackupRecord, record_id)
    if row is None or row.account_id != account_id:
        raise BackupNotFound(f"备份记录不存在：{record_id}")
    return row


def create_record(
    db: Session, *, account_id: int, filename: str, size_bytes: int, location: str, tiers: list[str],
    include_secrets: bool, summary: dict, storage: str = "local", storage_ref: int | None = None,
    passphrase_ciphertext: str | None = None,
) -> BackupDTO:
    row = BackupRecord(
        account_id=account_id, filename=filename, size_bytes=size_bytes, storage=storage, location=location,
        storage_ref=storage_ref, tiers=",".join(tiers), include_secrets=include_secrets, summary_json=summary,
        passphrase_ciphertext=passphrase_ciphertext)
    db.add(row)
    db.flush()
    return _dto(row)


def list_records(db: Session, *, account_id: int) -> list[BackupDTO]:
    rows = db.scalars(select(BackupRecord).where(BackupRecord.account_id == account_id)
                      .order_by(BackupRecord.id.desc()))
    return [_dto(r) for r in rows]


def get_record(db: Session, *, account_id: int, record_id: int) -> BackupDTO:
    return _dto(_own(db, account_id, record_id))


def update_summary(db: Session, *, account_id: int, record_id: int, summary: dict) -> None:
    """整个换掉给人看的摘要（导入历史记在这里面）。"""
    _own(db, account_id, record_id).summary_json = dict(summary)
    db.flush()


def delete_record(db: Session, *, account_id: int, record_id: int) -> None:
    db.delete(_own(db, account_id, record_id))
    db.flush()


def note_download(db: Session, *, account_id: int, record_id: int) -> None:
    row = _own(db, account_id, record_id)
    row.download_count += 1
    row.last_downloaded_at = _now()
    db.flush()


# ── 查看口令：限速 + 审计 ────────────────────────────────────────────────

def check_reveal_allowed(db: Session, *, account_id: int, record_id: int, now: datetime | None = None) -> None:
    """被锁就抛 `RevealLocked`。锁过期自动解开。"""
    row = _own(db, account_id, record_id)
    now = now or _now()
    if row.reveal_locked_until is not None:
        if row.reveal_locked_until > now:
            raise RevealLocked(row.reveal_locked_until)
        row.reveal_locked_until = None
        row.reveal_failures = 0
        db.flush()


def note_reveal_failure(db: Session, *, account_id: int, record_id: int, now: datetime | None = None) -> int:
    """记一次输错。返回还剩几次机会（0 = 刚被锁）。"""
    row = _own(db, account_id, record_id)
    row.reveal_failures += 1
    if row.reveal_failures >= MAX_REVEAL_FAILURES:
        row.reveal_locked_until = (now or _now()) + REVEAL_LOCK
    db.flush()
    return max(0, MAX_REVEAL_FAILURES - row.reveal_failures)


def reveal_passphrase(db: Session, *, account_id: int, record_id: int, key: str | list[str]) -> str | None:
    """取出口令明文（调用方已经验过登录密码），记下查看时间、清零失败计数。用户自带口令的记录返回 None。"""
    row = _own(db, account_id, record_id)
    if row.passphrase_ciphertext is None:
        return None
    plain = decrypt(row.passphrase_ciphertext, key=key)
    row.passphrase_viewed_at = _now()
    row.reveal_failures = 0
    row.reveal_locked_until = None
    db.flush()
    return plain


def stored_passphrase(db: Session, *, account_id: int, record_id: int, key: str | list[str]) -> str | None:
    """服务器代用户用「系统存档的口令」导入自己的备份（REST/AI 控制）。和 `reveal_passphrase` 不同：
    不记「查看」、不动限速——因为口令不会离开服务器。用户自带口令的记录返回 None。"""
    row = _own(db, account_id, record_id)
    return decrypt(row.passphrase_ciphertext, key=key) if row.passphrase_ciphertext is not None else None
