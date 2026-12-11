"""把附件传到账号指定的网盘并记下指针。只管自己是所有者的文库。

指针是相对路径 `<文库名>/<命名模板里的文件夹>/<附件现在的文件名>`，实际位置 = 网盘设置里的
「附件文件夹」+ 指针（换文件夹只要把文件整体搬过去，指针不用改）。服务器上的副本这一步**不删**。
已经有指针的跳过（`verify=True` 时核对文件还在不在，不在就按原路径补传），所以随时可以重跑。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.shell import storage_targets
from caps.remotestore import RemoteAuthError, RemoteExists, RemoteNotFound, RemoteStore, RemoteStoreError
from domain.attachments import AttachmentDTO, list_attachments_for_library, set_content, set_remote_location
from domain.libraries import list_libraries_for_account
from domain.works import WorkNotFound, get_work
from infra.db import bind_library

#: 连续失败这么多个就停：多半是网盘整个不通，没必要把几百个都试一遍
GIVE_UP_AFTER = 5
_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


@dataclass
class SyncResult:
    total: int = 0
    done: int = 0           # 现在在网盘上的（含以前传的）
    uploaded: int = 0       # 这次传的
    missing: int = 0        # 网盘和服务器上都没有，传不了
    changed: int = 0        # 网盘上那个路径的文件大小变了（被改过），不覆盖
    failed: int = 0
    error: str = ""


def drive_safe(path: str) -> str:
    """网盘路径里换掉 `;` `%` `#`：很多代理（实测 Cloudflare 前的 WebDAV）收到它们直接回 400。
    只改网盘上的名字，软件里的文件名不变。"""
    return path.replace(";", ",").replace("%", " pct").replace("#", "No.")


def status(db: Session, account_id: int) -> tuple[int, int]:
    """(记了网盘位置的, 全部) 附件数。"""
    done = total = 0
    for library in list_libraries_for_account(db, account_id, role="owner"):
        bind_library(db, library.id)
        for attachment in list_attachments_for_library(db, library_id=library.id):
            total += 1
            done += bool(attachment.remote_path)
    return done, total


def _same_content(store: RemoteStore, path: str, digest: str) -> bool:
    seen = hashlib.sha256()
    for chunk in store.get(path):
        seen.update(chunk)
    return seen.hexdigest() == digest


def _upload(store: RemoteStore, path: str, attachment: AttachmentDTO, blob_store) -> None:
    with blob_store.open(attachment.digest) as source:
        store.put(path, source)
    stored = store.stat(path)
    if stored is None or stored.size != attachment.size:
        raise RemoteStoreError("上传后网盘上的文件大小对不上")


def _place(store: RemoteStore, root: str, wanted: str, attachment: AttachmentDTO, taken: set[str],
           blob_store) -> str:
    """传到相对路径 `wanted`；重名就加 `(1)`、`(2)`。网盘上已经是同一份内容（上次传完没记上）就直接认领。"""
    stem, dot, ext = wanted.rpartition(".")
    if not dot or "/" in ext:
        stem, ext = wanted, ""
    number = 0
    while True:
        path = wanted if not number else f"{stem} ({number}){'.' + ext if ext else ''}"
        number += 1
        if path.lower() in taken:
            continue
        existing = store.stat(f"{root}/{path}")
        if existing is None:
            break
        if existing.size == attachment.size and _same_content(store, f"{root}/{path}", attachment.digest):
            return path
    _upload(store, f"{root}/{path}", attachment, blob_store)
    return path


def sync(
    db: Session, account_id: int, *, secret_key: str, blob_store,
    verify: bool = False, progress: Callable[[SyncResult], None] | None = None,
) -> SyncResult:
    """传所有还没传的附件。每传成一个就提交一次。"""
    # 函数内导入：shell 不在模块加载时依赖某个 feature（lint rule 7：删掉它不能让别的测试收集失败）
    from features.uploading import attachment_folder, resolve_naming_template
    target = storage_targets.attachment_target(db, account_id)
    if target is None:
        raise storage_targets.StorageError("还没有指定存附件的网盘")
    store = storage_targets.store_for(db, account_id, target.id, secret_key=secret_key)
    naming = resolve_naming_template(db, account_id=account_id)
    result = SyncResult()
    result.done, result.total = status(db, account_id)
    in_a_row = 0
    for library in list_libraries_for_account(db, account_id, role="owner"):
        bind_library(db, library.id)
        attachments = list_attachments_for_library(db, library_id=library.id)
        by_work: dict[int, list[AttachmentDTO]] = {}
        for attachment in attachments:
            by_work.setdefault(attachment.work_id, []).append(attachment)
        taken = {a.remote_path.lower() for a in attachments if a.remote_path}
        base = _UNSAFE.sub(" ", library.name).strip(" .") or str(library.id)
        for work_id, group in by_work.items():
            pending = [a for a in group if verify or not a.remote_path]
            if not pending:
                continue
            try:
                work = get_work(db, work_id, include_deleted=True)
            except WorkNotFound:
                result.failed += len(pending)
                continue
            db.commit()                                  # 读完就放掉事务：下面全是网络请求
            for attachment in pending:
                here = blob_store.exists(attachment.digest)
                try:
                    if attachment.remote_path:                       # 核对：文件还在不在
                        full = f"{target.attachment_folder}/{attachment.remote_path}"
                        found = store.stat(full)
                        in_a_row = 0
                        if found is not None:
                            result.changed += found.size != attachment.size
                            continue
                        if not here:
                            result.missing += 1
                            result.done -= 1
                            continue
                        _upload(store, full, attachment, blob_store)
                        result.uploaded += 1
                        continue
                    if not here:
                        result.missing += 1
                        continue
                    folder = attachment_folder(work, attachment, group, naming)
                    wanted = drive_safe("/".join(p for p in (base, folder, attachment.filename) if p))
                    path = _place(store, target.attachment_folder, wanted, attachment, taken, blob_store)
                except RemoteStoreError as exc:
                    result.failed += 1
                    result.error = str(exc)
                    in_a_row += 1
                    if isinstance(exc, RemoteAuthError) or in_a_row >= GIVE_UP_AFTER:
                        return result
                    continue
                in_a_row = 0
                set_remote_location(db, attachment.id, remote_path=path)
                db.commit()                      # 网络请求之间不占着写事务
                taken.add(path.lower())
                result.uploaded += 1
                result.done += 1
                if progress:
                    progress(result)
    return result


@dataclass
class MoveResult:
    total: int = 0
    moved: int = 0
    already: int = 0        # 新位置上已经有同样大小的文件（认为是搬过了）
    missing: int = 0        # 旧位置没有这个文件
    conflict: int = 0       # 新位置有个大小不同的文件，没覆盖
    failed: int = 0
    error: str = ""


def relocate(
    db: Session, account_id: int, *, secret_key: str, progress: Callable[[MoveResult], None] | None = None,
) -> MoveResult:
    """附件文件夹改过之后，把旧文件夹里的文件在网盘内部搬到新文件夹（不下载不重传，指针不变）。
    全部处理完且没有失败，才让设置不再记旧位置。"""
    target = storage_targets.attachment_target(db, account_id)
    if target is None or not target.attachment_from:
        return MoveResult()
    old, new = target.attachment_from, target.attachment_folder
    store = storage_targets.store_for(db, account_id, target.id, secret_key=secret_key)
    result = MoveResult()
    in_a_row = 0
    for library in list_libraries_for_account(db, account_id, role="owner"):
        bind_library(db, library.id)
        for attachment in list_attachments_for_library(db, library_id=library.id):
            if not attachment.remote_path:
                continue
            result.total += 1
            source, dest = f"{old}/{attachment.remote_path}", f"{new}/{attachment.remote_path}"
            try:
                store.move(source, dest)
                result.moved += 1
                in_a_row = 0
            except RemoteNotFound:
                found = store.stat(dest)
                if found is None:
                    result.missing += 1
                else:
                    result.already += found.size == attachment.size
                    result.conflict += found.size != attachment.size
                in_a_row = 0
            except RemoteExists:
                found = store.stat(dest)
                same = found is not None and found.size == attachment.size
                result.already += same
                result.conflict += not same
                in_a_row = 0
            except RemoteStoreError as exc:
                result.failed += 1
                result.error = str(exc)
                in_a_row += 1
                if isinstance(exc, RemoteAuthError) or in_a_row >= GIVE_UP_AFTER:
                    return result
                continue
            if progress and (result.moved + result.already) % 20 == 0:
                progress(result)
    if not result.failed and not result.conflict:
        storage_targets.finish_attachment_move(db, account_id, target.id)
        db.commit()
    return result


@dataclass
class TidyResult:
    total: int = 0
    moved: int = 0          # 在网盘内部改了名/换了文件夹
    same: int = 0           # 本来就是该有的名字
    missing: int = 0        # 网盘上找不到这个文件，没动
    failed: int = 0
    error: str = ""


def _free_name(store: RemoteStore, root: str, wanted: str, taken: set[str], current: str) -> str:
    """`wanted` 或带 `(1)`、`(2)` 的变体里第一个没被占的；自己现在的名字不算被占。"""
    stem, dot, ext = wanted.rpartition(".")
    if not dot or "/" in ext:
        stem, ext = wanted, ""
    number = 0
    while True:
        path = wanted if not number else f"{stem} ({number}){'.' + ext if ext else ''}"
        number += 1
        if path == current:
            return path
        if path.lower() in taken:
            continue
        if store.stat(f"{root}/{path}") is None:
            return path


def tidy(
    db: Session, account_id: int, *, secret_key: str, progress: Callable[[TidyResult], None] | None = None,
) -> TidyResult:
    """按**现在**的文献信息和命名规则，把网盘上已传的文件改成该有的名字（网盘内部移动，不重传）。
    改了题目/作者、换了命名模板之后用。移动成功才改指针；不碰不是系统传上去的文件。"""
    from features.uploading import attachment_folder, resolve_naming_template
    target = storage_targets.attachment_target(db, account_id)
    if target is None:
        raise storage_targets.StorageError("还没有指定存附件的网盘")
    store = storage_targets.store_for(db, account_id, target.id, secret_key=secret_key)
    naming = resolve_naming_template(db, account_id=account_id)
    root = target.attachment_folder
    result = TidyResult()
    in_a_row = 0
    for library in list_libraries_for_account(db, account_id, role="owner"):
        bind_library(db, library.id)
        attachments = list_attachments_for_library(db, library_id=library.id)
        by_work: dict[int, list[AttachmentDTO]] = {}
        for attachment in attachments:
            by_work.setdefault(attachment.work_id, []).append(attachment)
        taken = {a.remote_path.lower() for a in attachments if a.remote_path}
        base = _UNSAFE.sub(" ", library.name).strip(" .") or str(library.id)
        for work_id, group in by_work.items():
            if not any(a.remote_path for a in group):
                continue
            try:
                work = get_work(db, work_id, include_deleted=True)
            except WorkNotFound:
                continue
            db.commit()
            for attachment in group:
                if not attachment.remote_path:
                    continue
                result.total += 1
                folder = attachment_folder(work, attachment, group, naming)
                wanted = drive_safe("/".join(p for p in (base, folder, attachment.filename) if p))
                current = attachment.remote_path
                taken.discard(current.lower())
                try:
                    path = _free_name(store, root, wanted, taken, current)
                    if path != current:
                        try:
                            store.move(f"{root}/{current}", f"{root}/{path}")
                        except RemoteExists:                       # 被占了（不是系统传的），换下一个名字
                            taken.add(path.lower())
                            path = _free_name(store, root, wanted, taken, current)
                            store.move(f"{root}/{current}", f"{root}/{path}")
                except RemoteNotFound:
                    result.missing += 1
                    taken.add(current.lower())
                    continue
                except RemoteStoreError as exc:
                    result.failed += 1
                    result.error = str(exc)
                    taken.add(current.lower())
                    in_a_row += 1
                    if isinstance(exc, RemoteAuthError) or in_a_row >= GIVE_UP_AFTER:
                        return result
                    continue
                in_a_row = 0
                taken.add(path.lower())
                if path == current:
                    result.same += 1
                    continue
                set_remote_location(db, attachment.id, remote_path=path)
                db.commit()
                result.moved += 1
                if progress and result.moved % 20 == 0:
                    progress(result)
    return result


@dataclass
class MigrateResult:
    total: int = 0
    copied: int = 0         # 这次复制过去的
    already: int = 0        # 新网盘上本来就有同样大小的
    missing: int = 0        # 旧网盘上取不到
    conflict: int = 0       # 新网盘该位置有个大小不同的文件，没覆盖
    failed: int = 0
    error: str = ""
    switched: bool = False
    cancelled: bool = False   # 用户中途取消：已复制的留在新网盘上，没有切换


def migrate(
    db: Session, account_id: int, dest_id: int, *, secret_key: str, blob_store,
    progress: Callable[[MigrateResult], None] | None = None, should_stop: Callable[[], bool] | None = None,
) -> MigrateResult:
    """把附件从当前的附件网盘整个复制到另一个网盘（指针是相对路径，不用改），全部成功才把
    「附件存在这里」切到新网盘。旧网盘上的文件不删。可以中断重来：新网盘上已有的同样大小的文件跳过。"""
    import tempfile
    source_target = storage_targets.attachment_target(db, account_id)
    if source_target is None:
        raise storage_targets.StorageError("现在没有存附件的网盘，不用迁移")
    dest_target = storage_targets.get_target(db, account_id, dest_id)
    if dest_target.id == source_target.id:
        raise storage_targets.StorageError("新网盘就是现在存附件的网盘")
    source = storage_targets.store_for(db, account_id, source_target.id, secret_key=secret_key)
    dest = storage_targets.store_for(db, account_id, dest_target.id, secret_key=secret_key)
    result = MigrateResult()
    in_a_row = 0
    for library in list_libraries_for_account(db, account_id, role="owner"):
        bind_library(db, library.id)
        attachments = [a for a in list_attachments_for_library(db, library_id=library.id) if a.remote_path]
        db.commit()
        for attachment in attachments:
            if should_stop and should_stop():
                result.cancelled = True
                return result
            result.total += 1
            src = f"{source_target.attachment_folder}/{attachment.remote_path}"
            dst = f"{dest_target.attachment_folder}/{attachment.remote_path}"
            try:
                found = dest.stat(dst)
                if found is not None:
                    if found.size == attachment.size:
                        result.already += 1
                    else:
                        result.conflict += 1
                    in_a_row = 0
                    continue
                with tempfile.TemporaryFile() as spool:
                    if blob_store.exists(attachment.digest):
                        with blob_store.open(attachment.digest) as local:
                            while chunk := local.read(1 << 20):
                                spool.write(chunk)
                    else:
                        for chunk in source.get(src):
                            spool.write(chunk)
                    spool.seek(0)
                    dest.put(dst, spool)
                stored = dest.stat(dst)
                if stored is None or stored.size != attachment.size:
                    raise RemoteStoreError("复制后新网盘上的文件大小对不上")
                result.copied += 1
                in_a_row = 0
            except RemoteNotFound:
                result.missing += 1
                continue
            except RemoteStoreError as exc:
                result.failed += 1
                result.error = str(exc)
                in_a_row += 1
                if isinstance(exc, RemoteAuthError) or in_a_row >= GIVE_UP_AFTER:
                    return result
                continue
            if progress and result.copied % 10 == 0:
                progress(result)
    if not (result.failed or result.conflict or result.missing):
        storage_targets.set_attachments(db, account_id, dest_target.id, True)
        db.commit()
        result.switched = True
    return result


@dataclass
class CheckResult:
    total: int = 0
    ok: int = 0
    refound: int = 0        # 文件被挪过/改过名，按内容在网盘上找回来了，指针已改
    changed: list[int] = field(default_factory=list)   # 路径上有文件但内容变了（附件 id），等用户决定
    missing: int = 0        # 网盘上找不到，服务器上有（同步时会重传）
    lost: int = 0           # 网盘和服务器上都没有
    accepted: int = 0       # 用户选了接受新版本的
    failed: int = 0
    error: str = ""


def _digest_of(store: RemoteStore, path: str) -> tuple[str, int]:
    seen, size = hashlib.sha256(), 0
    for chunk in store.get(path):
        seen.update(chunk)
        size += len(chunk)
    return seen.hexdigest(), size


def check_index(
    db: Session, account_id: int, *, secret_key: str, blob_store, accept_changed: bool = False,
    progress: Callable[[CheckResult], None] | None = None,
) -> CheckResult:
    """核对网盘上的文件和记录对不对得上，把被挪走/改名的文件按内容找回来。

    - 指针处有文件且大小一致 → 正常（不下载；要逐字节核对用同步里的「核对」）。
    - 否则在网盘上**没有任何记录指着**的文件里，找大小一样的，下载算 sha256，对上了就把指针改过去。
    - 指针处有文件但内容变了、又没找回 → 记下来；`accept_changed` 才接受网盘上的新版本
      （更新记录里的哈希和大小，旧字节交给「记账后再删」）。接受是**网盘 → 记录**，从不写回网盘。
    """
    target = storage_targets.attachment_target(db, account_id)
    if target is None:
        raise storage_targets.StorageError("还没有指定存附件的网盘")
    store = storage_targets.store_for(db, account_id, target.id, secret_key=secret_key)
    root = target.attachment_folder
    prefix = root + "/"
    listing = {o.path[len(prefix):]: o.size for o in store.list(root) if o.path.startswith(prefix)}
    result = CheckResult()
    everything: list[tuple[int, AttachmentDTO]] = []
    for library in list_libraries_for_account(db, account_id, role="owner"):
        bind_library(db, library.id)
        for a in list_attachments_for_library(db, library_id=library.id):
            if a.remote_path:
                everything.append((library.id, a))
    db.commit()
    claimed = {a.remote_path for _, a in everything}
    unclaimed: dict[int, list[str]] = {}
    for path, size in listing.items():
        if path not in claimed:
            unclaimed.setdefault(size, []).append(path)
    for library_id, attachment in everything:
        result.total += 1
        path = attachment.remote_path
        if listing.get(path) == attachment.size:
            result.ok += 1
            continue
        try:
            found = next((c for c in unclaimed.get(attachment.size, [])
                          if _digest_of(store, f"{root}/{c}")[0] == attachment.digest), None)
            if found is not None:
                unclaimed[attachment.size].remove(found)
                bind_library(db, library_id)
                set_remote_location(db, attachment.id, remote_path=found)
                db.commit()
                result.refound += 1
            elif path in listing:                                      # 路径上的文件变了
                if accept_changed:
                    stored = blob_store.put(store_stream(store, f"{root}/{path}")).blob
                    bind_library(db, library_id)
                    set_content(db, attachment.id, digest=stored.digest, size=stored.size)
                    db.commit()
                    blob_store.delete(attachment.digest)               # 记账：没人用了才真删
                    result.accepted += 1
                else:
                    result.changed.append(attachment.id)
            elif blob_store.exists(attachment.digest):
                result.missing += 1
            else:
                result.lost += 1
        except RemoteStoreError as exc:
            result.failed += 1
            result.error = str(exc)
            if isinstance(exc, RemoteAuthError):
                return result
        if progress and (result.refound + result.accepted) % 10 == 0:
            progress(result)
    return result


def store_stream(store: RemoteStore, path: str):
    """把网盘上的文件做成可 `read` 的流，给 `BlobStore.put` 用。"""
    from app.shell.attachment_fetch import _IterStream
    return _IterStream(store.get(path))
