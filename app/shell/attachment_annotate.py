"""PDF 批注保存：把一条附件的内容换成带批注的新文件（批注写在 PDF 里，不开软件、别人拿到文件也能看）。

顺序是为「中途断了也能被现有机制修好」排的：

1. 新字节先存进服务器（按摘要，不覆盖任何东西）；
2. 网盘上先传到临时名字并核对大小（此时原文件原封不动）；
3. 改记录（摘要、大小）并提交；
4. 网盘上删旧文件、临时名字改回原路径；
5. 旧字节交给「记账后再删」（等一阵才真删，当保存出错时的后悔窗口）。

断在 2 之前：什么都没变。断在 3 和 4 之间：记录是新的、网盘路径上还是旧文件、临时文件里是新内容——
「检查索引」会按内容把指针认到临时文件上。覆盖前先核对网盘文件还是我们记的那一版，被别的工具改过就不动，让用户先处理。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.shell import storage_targets
from caps.remotestore import RemoteStoreError
from domain.attachments import AttachmentDTO, get_attachment, set_content

log = logging.getLogger(__name__)


class AnnotateConflict(Exception):
    """别人（或别的工具）先改过了，这次保存没有生效。`str(error)` 是给用户看的话。"""


class AnnotateRejected(Exception):
    """交上来的不是可以换进去的 PDF。"""


@dataclass
class Saved:
    attachment: AttachmentDTO
    changed: bool
    warning: str = ""        # 记录已经更新，但网盘上的收尾没做完（检查索引能补上）


def replace_content(
    db: Session, account_id: int, attachment_id: int, source, *, base_digest: str, blob_store, secret_key: str,
) -> Saved:
    current = get_attachment(db, attachment_id)
    if current.content_type != "application/pdf":
        raise AnnotateRejected("只有 PDF 附件能保存批注")
    if current.digest != base_digest:
        raise AnnotateConflict("这个附件的内容已经变了（可能在别处保存过批注），请刷新页面后再批注")
    stored = blob_store.put(source).blob
    with blob_store.open(stored.digest) as written:
        header = written.read(5)
    if header != b"%PDF-":
        if stored.digest != current.digest:
            blob_store.delete(stored.digest)
        raise AnnotateRejected("提交的内容不是 PDF")
    if stored.digest == current.digest:
        return Saved(current, changed=False)

    target = storage_targets.attachment_target(db, account_id) if current.remote_path else None
    drive = temp = None
    path = ""
    if target is not None:
        path = f"{target.attachment_folder}/{current.remote_path}"
        drive = storage_targets.store_for(db, account_id, target.id, secret_key=secret_key)
        try:
            found = drive.stat(path)
            if found is not None and found.size != current.size:
                blob_store.delete(stored.digest)
                raise AnnotateConflict(
                    "网盘上的这个文件已经被别的工具改过了，先到 设置→网盘 点「检查索引」处理，再保存批注")
            temp = f"{path}.part-{uuid.uuid4().hex[:8]}"
            with blob_store.open(stored.digest) as new_bytes:
                drive.put(temp, new_bytes)
            copied = drive.stat(temp)
            if copied is None or copied.size != stored.size:
                raise RemoteStoreError("上传后网盘上的文件大小对不上")
        except RemoteStoreError as error:
            blob_store.delete(stored.digest)
            raise AnnotateConflict(f"没能保存到网盘，原文件没有改动：{error}") from error

    updated = set_content(db, attachment_id, digest=stored.digest, size=stored.size)
    db.commit()
    warning = ""
    if drive is not None:
        try:
            drive.delete(path)
            drive.move(temp, path)
        except RemoteStoreError as error:
            warning = f"批注已保存，但网盘上的收尾没做完（{error}）。到 设置→网盘 点「检查索引」会自动补上"
            log.warning("附件 %s 批注保存后网盘收尾失败：%s", attachment_id, error)
    blob_store.delete(current.digest)
    return Saved(updated, changed=True, warning=warning)
