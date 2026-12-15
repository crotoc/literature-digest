"""后台任务：导出到 Zotero。逻辑在 `app/shell/library_export.py`。"""

from __future__ import annotations

import time

from sqlalchemy.orm import Session

from app.shell import library_export as service
from app.shell.deps import blob_store
from domain.jobs import JobDTO, create_job, list_active_jobs, update_counts

JOB_KIND_ZOTERO_EXPORT = "zotero_export"
EXPORT_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}


def active_tokens(db: Session, account_id: int) -> set[str]:
    return {job.payload.get("token") for job in list_active_jobs(db, account_id=account_id)
            if job.kind == JOB_KIND_ZOTERO_EXPORT}


def enqueue_export(db: Session, account_id: int, export: service.Draft) -> JobDTO:
    meta = export.meta
    return create_job(db, account_id=account_id, library_id=meta["library_id"], kind=JOB_KIND_ZOTERO_EXPORT,
                      payload={"token": export.token}, counts={"total": meta["total"], "done": 0})


def run_export_job(db: Session, job: JobDTO) -> None:
    last = [0.0]

    def report(done: int, total: int) -> None:
        if time.monotonic() - last[0] >= 1:
            last[0] = time.monotonic()
            update_counts(db, job.id, {"total": total, "done": done})
            db.commit()

    service.run(db, job.account_id, job.payload["token"], blob_store=blob_store(), on_progress=report)
