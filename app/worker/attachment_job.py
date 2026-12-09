"""「附件传到网盘」的后台任务：页面上点「立即同步」，或每十分钟看一眼有没有没传的。"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.shell import attachment_sync, backups, storage_targets
from app.shell.deps import blob_store
from domain.jobs import JobDTO, create_job, list_jobs, update_counts
from domain.schedules import list_due_schedules, mark_run

JOB_KIND_ATTACHMENT_SYNC = "attachment_sync"
ATTACHMENT_SYNC_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}


def enqueue_attachment_sync(db: Session, *, account_id: int, verify: bool = False) -> JobDTO:
    """`verify`：顺带核对已记位置的文件还在不在（手动点同步、换网盘时）。"""
    for state in ("queued", "running"):
        for job in list_jobs(db, account_id=account_id, kind=JOB_KIND_ATTACHMENT_SYNC, status=state):
            return job
    return create_job(db, account_id=account_id, kind=JOB_KIND_ATTACHMENT_SYNC, payload={"verify": verify})


def enqueue_due_syncs(db: Session, *, as_of: datetime | None = None) -> list[JobDTO]:
    """到点了且真有没传的附件才排任务，免得后台列表里全是空跑。"""
    moment = as_of or datetime.now(UTC).replace(tzinfo=None)
    jobs = []
    for schedule in list_due_schedules(db, as_of=moment):
        if schedule.target_kind != storage_targets.SYNC_SCHEDULE_KIND:
            continue
        done, total = attachment_sync.status(db, schedule.account_id)
        if done < total:
            jobs.append(enqueue_attachment_sync(db, account_id=schedule.account_id))
        mark_run(db, target_kind=storage_targets.SYNC_SCHEDULE_KIND, target_id=schedule.target_id, when=moment)
    return jobs


def run_attachment_sync_job(db: Session, job: JobDTO) -> None:
    def report(result) -> None:
        update_counts(db, job.id, {"total": result.total, "done": result.done})
        db.commit()

    try:
        result = attachment_sync.sync(
            db, job.account_id, secret_key=backups.default_paths().secret_key, blob_store=blob_store(),
            progress=report, verify=bool(job.payload.get("verify")))
    except storage_targets.StorageError as exc:
        update_counts(db, job.id, {"error": str(exc)})
        db.commit()
        raise
    counts = {"total": result.total, "done": result.done, "uploaded": result.uploaded,
              "missing": result.missing, "changed": result.changed, "failed": result.failed}
    if result.error:
        counts["error"] = result.error
    update_counts(db, job.id, counts)
    db.commit()
    if result.failed:
        raise storage_targets.StorageError(result.error or "有附件没传上去")
