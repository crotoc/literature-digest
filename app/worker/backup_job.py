"""「备份到网盘」的后台任务：手动点「立即备份」和定时到点都走这里。口令不进任务参数。"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.shell import backups, storage_targets
from domain.accounts import get_account
from domain.jobs import JobDTO, create_job, list_jobs
from domain.schedules import list_due_schedules, mark_run

JOB_KIND_REMOTE_BACKUP = "remote_backup"
REMOTE_BACKUP_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}


def enqueue_remote_backup(
    db: Session, *, account_id: int, target_id: int, tiers: set[str] | None = None,
    include_secrets: bool | None = None,
) -> JobDTO:
    """同一个目标、同样内容的任务已经在排队或在跑就用那一条，不重复备份。"""
    storage_targets.get_target(db, account_id, target_id)          # 不存在/不是自己的就报错
    payload: dict = {"target_id": target_id}
    if tiers is not None:
        storage_targets.check_contents(tiers)
        payload["tiers"] = sorted(tiers)
    if include_secrets is not None:
        payload["include_secrets"] = include_secrets
    for status in ("queued", "running"):
        for job in list_jobs(db, account_id=account_id, status=status):
            if job.kind == JOB_KIND_REMOTE_BACKUP and job.payload == payload:
                return job
    return create_job(db, account_id=account_id, kind=JOB_KIND_REMOTE_BACKUP, payload=payload)


def enqueue_due_backups(db: Session, *, as_of: datetime | None = None) -> list[JobDTO]:
    moment = as_of or datetime.now(UTC).replace(tzinfo=None)
    jobs = []
    for schedule in list_due_schedules(db, as_of=moment):
        if schedule.target_kind != storage_targets.SCHEDULE_KIND:
            continue
        try:
            jobs.append(enqueue_remote_backup(db, account_id=schedule.account_id, target_id=schedule.target_id))
        except storage_targets.StorageError:
            pass                                    # 目标没了；照样记 last_run，免得每轮都认领
        mark_run(db, target_kind=storage_targets.SCHEDULE_KIND, target_id=schedule.target_id, when=moment)
    return jobs


def run_remote_backup_job(db: Session, job: JobDTO) -> None:
    tiers = job.payload.get("tiers")
    backups.create_remote_backup(
        db, get_account(db, job.account_id), int(job.payload["target_id"]),
        tiers=None if tiers is None else set(tiers), include_secrets=job.payload.get("include_secrets"))
