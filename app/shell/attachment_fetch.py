"""附件字节不在服务器上时，按指针从用户的网盘取回来。

打开附件（查看、下载）之前调一次 `ensure_local`：服务器上有就什么都不做；没有就用附件记的
相对路径去「附件网盘」取，按摘要校验后放回本地，之后的读取（含分块、Range）照旧走本地。
取回的内容和记录的摘要对不上就不留下来，当作没取到。
"""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.shell import storage_targets
from caps.blobstore import BlobStoreError
from caps.remotestore import RemoteNotFound, RemoteStoreError
from domain.attachments import AttachmentDTO

log = logging.getLogger(__name__)


class AttachmentUnavailable(Exception):
    """服务器上没有、网盘上也取不回来。`str(error)` 是给用户看的原因。"""


class _IterStream:
    """把字节块迭代器包成只会 `read(n)` 的流，给 `BlobStore.put` 用。"""

    def __init__(self, chunks) -> None:
        self._chunks, self._buffer = iter(chunks), b""

    def read(self, size: int = -1) -> bytes:
        while size < 0 or len(self._buffer) < size:
            try:
                self._buffer += next(self._chunks)
            except StopIteration:
                break
        if size < 0:
            data, self._buffer = self._buffer, b""
        else:
            data, self._buffer = self._buffer[:size], self._buffer[size:]
        return data


def ensure_local(db: Session, account_id: int, attachment: AttachmentDTO, *, blob_store, secret_key: str) -> bool:
    """保证附件的字节在服务器上。返回 True 表示这次是从网盘取回来的。"""
    if blob_store.exists(attachment.digest):
        blob_store.touch(attachment.digest)          # 记一笔「刚用过」，缓存清理按它排
        return False
    target = storage_targets.attachment_target(db, account_id)
    if not attachment.remote_path or target is None:
        raise AttachmentUnavailable("服务器上没有这个文件，也没有设置可以取回它的网盘")
    path = f"{target.attachment_folder}/{attachment.remote_path}"
    try:
        store = storage_targets.store_for(db, account_id, target.id, secret_key=secret_key)
        blob_store.put(_IterStream(store.get(path)), expected_digest=attachment.digest)
    except RemoteNotFound:
        raise AttachmentUnavailable(f"网盘上找不到这个文件（{path}）") from None
    except (RemoteStoreError, storage_targets.StorageError) as error:
        raise AttachmentUnavailable(f"从网盘取回失败：{error}") from error
    except BlobStoreError:
        raise AttachmentUnavailable(
            "网盘上的文件和记录的内容对不上，没有使用。可能被别的工具改过，到设置→网盘点「检查索引」") from None
    log.info("附件 %s 从网盘取回：%s", attachment.id, path)
    if target.attachment_evict:
        # 取回的文件进了缓存，排一次同步让缓存超上限时清理（函数内导入：shell 不在加载时依赖 worker）
        from app.worker.attachment_job import enqueue_attachment_sync
        enqueue_attachment_sync(db, account_id=account_id)
    return True


def ensure_works_local(db: Session, account_id: int, work_ids, *, blob_store, secret_key: str) -> None:
    """导出带附件之前：这些文献的附件字节都先确保在服务器上。"""
    from domain.attachments import list_attachments_for_work
    for work_id in work_ids:
        for attachment in list_attachments_for_work(db, work_id):
            ensure_local(db, account_id, attachment, blob_store=blob_store, secret_key=secret_key)
