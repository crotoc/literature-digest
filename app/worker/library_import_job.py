"""文献库导入的两种后台任务：先分析（给预览），用户确认后分段入库。逻辑在 `app/shell/library_import.py`。

**分段**：同一账号的任务是一个接一个跑的，几千篇的导入会让 AI 点评、取全文一直排队。所以每段
大约两分钟，没做完就再排一个新任务到队尾，让别的先跑。
"""

from __future__ import annotations

import time

from sqlalchemy.orm import Session

from app.shell import library_import as service
from app.shell.deps import blob_store
from app.shell.storage_targets import StorageError
from caps.archive import ArchiveError
from caps.remotestore import RemoteStoreError
from domain.jobs import JobDTO, create_job, list_active_jobs, update_counts

JOB_KIND_IMPORT_ANALYSE = "library_import_analyse"
JOB_KIND_LIBRARY_IMPORT = "library_import"
IMPORT_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}
SLICE_SECONDS = 120.0
KINDS = (JOB_KIND_IMPORT_ANALYSE, JOB_KIND_LIBRARY_IMPORT)


def active_tokens(db: Session, account_id: int) -> set[str]:
    return {job.payload.get("token") for job in list_active_jobs(db, account_id=account_id) if job.kind in KINDS}


def _enqueue(db: Session, account_id: int, draft: service.Draft, kind: str, counts: dict | None = None) -> JobDTO:
    return create_job(db, account_id=account_id, library_id=draft.meta["library_id"], kind=kind,
                      payload={"token": draft.token}, counts=counts)


def enqueue_analyse(db: Session, account_id: int, draft: service.Draft) -> JobDTO:
    return _enqueue(db, account_id, draft, JOB_KIND_IMPORT_ANALYSE)


def enqueue_import(db: Session, account_id: int, draft: service.Draft, counts: dict | None = None) -> JobDTO:
    total = (draft.meta.get("summary") or {}).get("total", 0)
    return _enqueue(db, account_id, draft, JOB_KIND_LIBRARY_IMPORT, counts or {"total": total, "done": 0, "failed": 0})


def run_analyse_job(db: Session, job: JobDTO) -> None:
    service.analyse(db, job.account_id, job.payload["token"])


def run_import_job(db: Session, job: JobDTO) -> None:
    draft = service.get_draft(job.account_id, job.payload["token"])
    total = (draft.meta.get("summary") or {}).get("total", 0)
    last = [0.0]
    counts = dict(job.counts)

    def report(totals: dict) -> None:
        # 横幅把 total 以外的数字全加起来当「已完成」，所以这里只放文献数，附件和字节在弹框里看
        counts.update(total=total, done=totals["done"] - totals["failed"], failed=totals["failed"])
        if time.monotonic() - last[0] >= 1:
            last[0] = time.monotonic()
            update_counts(db, job.id, counts)
            db.commit()

    try:
        more = service.run_slice(db, job.account_id, draft.token, blob_store=blob_store(), seconds=SLICE_SECONDS,
                                 on_progress=report)
    except (service.LibraryImportError, StorageError, RemoteStoreError, ArchiveError) as exc:
        db.rollback()                              # 附件来源打不开：停下来说清楚，用户修好后点「继续」
        service.pause(job.account_id, draft.token, str(exc))
        more = False
    update_counts(db, job.id, counts)
    if more:
        enqueue_import(db, job.account_id, draft, counts)
    db.commit()
