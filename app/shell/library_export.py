"""导出到 Zotero：后台生成一个能被 Zotero 直接导入的包，完成后下载。格式在 `features/exporting`。

两种：带文件（zip：一个 .bib + 附件）、只带指针（一个 .bib，附件路径指向用户电脑上同步的网盘文件夹）。
库里的附件名和指针一个都不改。结果放 `<data>/exports/<账号>/<token>/`，留 7 天。
"""

from __future__ import annotations

import re
import shutil
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app.shell.attachment_fetch import AttachmentUnavailable, ensure_local
from app.shell.backups import default_paths, free_bytes
from app.shell.library_import import DISK_RESERVE, Draft

ZIP, POINTERS = "zip", "pointers"
KEEP_DAYS = 7
QUEUED, DONE, FAILED = "queued", "done", "error"


class LibraryExportError(Exception):
    """消息给用户看。"""


def _root(account_id: int) -> Path:
    return default_paths().backups_dir.parent / "exports" / str(account_id)


def create(account_id: int, library_id: int, *, work_ids: list[int], mode: str, root: str = "") -> Draft:
    if mode not in (ZIP, POINTERS):
        raise LibraryExportError("不认识的导出方式")
    if mode == POINTERS and not root.strip():
        raise LibraryExportError("填附件文件夹在你电脑上的位置")
    if not work_ids:
        raise LibraryExportError("没有要导出的文献")
    folder = _root(account_id)
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.iterdir():
        if old.is_dir() and time.time() - old.stat().st_mtime > KEEP_DAYS * 86400:
            shutil.rmtree(old, ignore_errors=True)
    token = uuid.uuid4().hex
    (folder / token).mkdir(mode=0o700)
    job = Draft(account_id, token, folder / token)
    job.update(library_id=library_id, mode=mode, root=root.strip()[:1000], work_ids=work_ids, state=QUEUED,
               total=len(work_ids), created_at=datetime.now(UTC).isoformat(timespec="seconds"))
    return job


def get(account_id: int, token: str) -> Draft:
    path = _root(account_id) / token
    if not re.fullmatch(r"[0-9a-f]{32}", token or "") or not (path / "meta.json").is_file():
        raise LibraryExportError("这份导出已经过期，请重新导出")
    return Draft(account_id, token, path)


def recent(account_id: int) -> list[Draft]:
    found = [Draft(account_id, p.name, p) for p in _root(account_id).glob("*") if (p / "meta.json").is_file()]
    return sorted(found, key=lambda d: d.meta.get("created_at", ""), reverse=True)


def result_file(job: Draft) -> tuple[Path, str]:
    """`(文件, 下载叫什么)`。"""
    meta = job.meta
    path = job.path / "result"
    if meta.get("state") != DONE or not path.is_file():
        raise LibraryExportError("还没导出完")
    return path, f"ScholarMind-Zotero-{meta['created_at'][:10]}.{'zip' if meta['mode'] == ZIP else 'bib'}"


def run(
    db: Session, account_id: int, token: str, *, blob_store,
    on_progress: Callable[[int, int], None] = lambda done, total: None,
) -> None:
    """worker 调。失败的原因写进 meta，不抛。"""
    from features.exporting import FileUnavailable, write_zotero_zip, zotero_pointers  # 延迟 import：lint rule 7

    job = get(account_id, token)
    meta = job.meta
    target, temp = job.path / "result", job.path / "result.part"

    def open_file(attachment):
        if free_bytes() < DISK_RESERVE:
            raise LibraryExportError("服务器磁盘空间不够，导出停下来了")
        try:
            ensure_local(db, account_id, attachment, blob_store=blob_store, secret_key=default_paths().secret_key)
        except AttachmentUnavailable as exc:
            raise FileUnavailable(str(exc)) from exc
        return blob_store.open(attachment.digest)

    try:
        if meta["mode"] == ZIP:
            with temp.open("wb") as out:
                result = write_zotero_zip(
                    db, out, library_id=meta["library_id"], work_ids=meta["work_ids"], open_file=open_file,
                    on_progress=on_progress)
        else:
            text, result = zotero_pointers(
                db, library_id=meta["library_id"], work_ids=meta["work_ids"], root=meta["root"])
            temp.write_text(text, encoding="utf-8")
        temp.replace(target)
    except LibraryExportError as exc:
        temp.unlink(missing_ok=True)
        job.update(state=FAILED, error=str(exc))
        return
    except BaseException:
        temp.unlink(missing_ok=True)
        job.update(state=FAILED, error="导出出错了，请再试一次")
        raise
    job.update(state=DONE, work_ids=[], works=result.works, files=result.files, bytes=target.stat().st_size,
               missing=[list(m) for m in result.missing[:2000]], missing_count=len(result.missing))


def status(job: Draft, *, active: bool) -> dict:
    meta = job.meta
    state = meta["state"]
    if state == QUEUED and not active:
        state = FAILED
    return {
        "token": job.token, "state": state, "mode": meta["mode"], "created_at": meta["created_at"],
        "total": meta["total"], "works": meta.get("works"), "files": meta.get("files"), "bytes": meta.get("bytes"),
        "missing": meta.get("missing") or [], "missing_count": meta.get("missing_count", 0),
        "error": meta.get("error") or ("导出中途停了，请再试一次" if state == FAILED else None),
    }


def notices(account_id: int) -> list[dict]:
    """导出好了、还没看过的，导航栏上提醒。"""
    return [{"token": job.token, "library_id": job.meta["library_id"],
             "text": "Zotero 导出好了，去下载" if job.meta["state"] == DONE else "Zotero 导出失败"}
            for job in recent(account_id) if job.meta.get("state") in (DONE, FAILED) and not job.flag("seen")]
