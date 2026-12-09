"""附件传到网盘后，释放服务器上的副本。

字节是全站一份、按内容寻址的，几个文库（甚至几个账号）可能指着同一个文件。所以一个文件**只有在
所有引用它的附件都满足下面两条时才删**：

1. 已经传到了它所属账号的网盘（记了指针）；
2. 那个账号的附件网盘开着「不在服务器留副本」。

有一个文库查不了就整轮放弃，什么都不删。删掉之后读取走 `attachment_fetch` 从网盘取回。

满足条件的文件里，最近用过的留在服务器上当缓存，直到占满设置的上限（0 就是一传好就删），
超出的按最久没用的先删。「用过」= 写入或被打开过（`attachment_fetch` 每次命中都记一笔）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.shell import storage_targets
from domain.accounts import list_account_ids
from domain.attachments import list_attachments_by_digests, list_attachments_for_library
from domain.libraries import list_libraries_for_account
from infra.db import bind_account, bind_library

log = logging.getLogger(__name__)


@dataclass
class EvictResult:
    freed: int = 0          # 删掉了几个文件
    freed_bytes: int = 0
    kept: int = 0           # 留在服务器上的（别处没传好 / 没开开关 / 在缓存额度内）


def _allows(db: Session, account_id: int, cache: dict[int, bool]) -> bool:
    if account_id not in cache:
        bind_account(db, account_id)
        target = storage_targets.attachment_target(db, account_id)
        cache[account_id] = bool(target and target.attachment_evict)
    return cache[account_id]


def evict(db: Session, account_id: int, *, blob_store) -> EvictResult:
    """释放这个账号文库里「全站都已安全上网盘」的附件的服务器副本。"""
    result = EvictResult()
    bind_account(db, account_id)
    target = storage_targets.attachment_target(db, account_id)
    if target is None or not target.attachment_evict:
        return result
    candidates: dict[str, int] = {}                       # digest → size
    for library in list_libraries_for_account(db, account_id, role="owner"):
        bind_library(db, library.id)
        for attachment in list_attachments_for_library(db, library_id=library.id):
            if attachment.remote_path and blob_store.exists(attachment.digest):
                candidates[attachment.digest] = attachment.size
    if not candidates:
        return result
    safe = set(candidates)
    allowed: dict[int, bool] = {}
    for owner_id in list_account_ids(db):
        bind_account(db, owner_id)
        for library in list_libraries_for_account(db, owner_id, role="owner"):
            bind_library(db, library.id)
            for attachment in list_attachments_by_digests(db, safe):
                if not attachment.remote_path or not _allows(db, owner_id, allowed):
                    safe.discard(attachment.digest)
                bind_library(db, library.id)
    # 缓存：安全可删的里面，最近用过的留着，直到占满上限；剩下的删
    budget = target.attachment_cache_mb * 1024 * 1024
    kept_bytes = 0
    for digest in sorted(safe, key=blob_store.last_used, reverse=True):
        size = candidates[digest] or 0
        if kept_bytes + size <= budget:
            kept_bytes += size
            safe.discard(digest)
    for digest in safe:
        if blob_store.evict(digest):
            result.freed += 1
            result.freed_bytes += candidates[digest] or 0
    result.kept = len(candidates) - result.freed
    if result.freed:
        log.info("释放了服务器上 %d 个附件副本（%d 字节）", result.freed, result.freed_bytes)
    return result
