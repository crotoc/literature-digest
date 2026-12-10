"""附件字节的删除：先记账，过一阵核对**所有文库**都不用了才真删。

字节是全站一份、按内容寻址的，几个文库可能指着同一个文件；而删附件的那一刻只看得见自己这个文库
（分库后别的文库在别的数据库里）。直接删会让别的文库的 PDF 凭空消失。

只处理明确被删过的文件，从不扫目录清「看起来没人用」的东西。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from sqlalchemy.orm import Session

from caps.blobstore import key_for
from domain.accounts import list_account_ids
from domain.attachments import count_references
from domain.libraries import list_libraries_for_account
from infra.db import bind_account, bind_library

log = logging.getLogger(__name__)

#: 记账后至少等这么久：同样内容的新上传是「先落字节、后提交记录」，立刻清会删掉它；
#: 批注保存换掉旧版本后，这段时间也是出错时的后悔窗口（7 天）
GRACE_SECONDS = 7 * 24 * 3600


def marks_dir(blob_root: Path) -> Path:
    return Path(blob_root) / ".pending-delete"


class DeferredDeleteBackend:
    """包住真正的存储后端：`delete` 只记一笔，真删由 `sweep` 做。"""

    def __init__(self, inner, marks: Path) -> None:
        self._inner, self._marks = inner, Path(marks)

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def finalize(self, pending: str, key: str) -> bool:
        (self._marks / key.rsplit("/", 1)[-1]).unlink(missing_ok=True)       # 又有人存了同样内容
        return self._inner.finalize(pending, key)

    def evict(self, key: str) -> bool:
        """真删，不记账（调用方已确认别处有完整副本）。同时撤掉可能存在的删除记账。"""
        (self._marks / key.rsplit("/", 1)[-1]).unlink(missing_ok=True)
        return self._inner.delete(key)

    def delete(self, key: str) -> bool:
        if not self._inner.exists(key):
            return False
        self._marks.mkdir(parents=True, exist_ok=True)
        (self._marks / key.rsplit("/", 1)[-1]).touch()
        return True


def _libraries(db: Session) -> set[int]:
    found: set[int] = set()
    for account_id in list_account_ids(db):
        bind_account(db, account_id)
        found.update(library.id for library in list_libraries_for_account(db, account_id))
    return found


def sweep(db: Session, backend, marks: Path, *, grace: float = GRACE_SECONDS) -> int:
    """清掉记过账、且没有任何文库还在用的文件，返回删了几个。有一个文库查不了就整轮放弃。"""
    marks = Path(marks)
    if not marks.is_dir():
        return 0
    due = [m for m in marks.iterdir() if time.time() - m.stat().st_mtime >= grace]
    if not due:
        return 0
    in_use: set[str] = set()
    for library_id in sorted(_libraries(db)):
        bind_library(db, library_id)
        in_use.update(m.name for m in due if m.name not in in_use and count_references(db, m.name))
    removed = 0
    for mark in due:
        if mark.name not in in_use:
            removed += bool(backend.delete(key_for(mark.name)))
        mark.unlink(missing_ok=True)
    if removed:
        log.info("清掉了 %d 个没人用的附件文件", removed)
    return removed
