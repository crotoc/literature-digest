"""备份的后台任务：页面上「生成备份」「立即备份」和定时到点都走这里。

进度写在任务的 `counts`（`total`=100、`done`=百分比、`stage`=阶段），备份页按它画进度条。
网盘备份的口令不进任务参数；本机备份的口令要交给 worker，只放密文，读走就抹掉。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.shell import backups, storage_targets
from caps.sealedstream import check_passphrase
from caps.secrets import decrypt, encrypt
from domain.accounts import get_account
from domain.jobs import JobDTO, create_job, list_jobs, update_counts, update_payload
from domain.schedules import list_due_schedules, mark_run

JOB_KIND_REMOTE_BACKUP = "remote_backup"
REMOTE_BACKUP_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}
JOB_KIND_LOCAL_BACKUP = "local_backup"
LOCAL_BACKUP_TRANSITIONS = REMOTE_BACKUP_TRANSITIONS


def enqueue_local_backup(
    db: Session, *, account_id: int, tiers: set[str], include_secrets: bool, passphrase: str | None,
) -> tuple[JobDTO, str | None]:
    """排一个本机备份。返回 (任务, 系统生成的口令——给页面显示；自带口令时为 None)。
    参数不对在这里就报错，不等到后台。"""
    storage_targets.check_contents(tiers)
    generated = None if passphrase is not None else storage_targets.generate_passphrase()
    secret = passphrase if passphrase is not None else generated
    check_passphrase(secret)
    contents = {"tiers": sorted(tiers), "include_secrets": include_secrets}
    for status in ("queued", "running"):
        for job in list_jobs(db, account_id=account_id, kind=JOB_KIND_LOCAL_BACKUP, status=status):
            if all(job.payload.get(key) == value for key, value in contents.items()):
                raise storage_targets.StorageError("同样内容的备份正在进行，等它完成再点")
    payload = {**contents, "keep_passphrase": generated is not None,
               "sealed_passphrase": encrypt(secret, key=backups.default_paths().passphrase_key)}
    return create_job(db, account_id=account_id, kind=JOB_KIND_LOCAL_BACKUP, payload=payload), generated


def _reporter(db: Session, job_id: int):
    """把进度写进任务行，最多一秒一次。写不进去（库正忙）就算了，不能因此弄坏备份。"""
    last: list = [0.0, ""]

    def report(stage: str, done: int, total: int) -> None:
        percent = min(100, done * 100 // total) if total > 0 else 100
        now = time.monotonic()
        if stage == last[1] and now - last[0] < 1:
            return
        last[:] = [now, stage]
        try:
            update_counts(db, job_id, {"total": 100, "done": percent, "stage": stage})
            db.commit()
        except OperationalError:
            db.rollback()

    return report


def _run_reported(db: Session, job: JobDTO, make) -> None:
    """跑 `make(progress)` 出一条备份记录，把结果（记录号或失败原因）留在任务上。"""
    try:
        record = make(_reporter(db, job.id))
    except Exception as exc:
        db.rollback()
        known = (backups.BackupError, storage_targets.StorageError)
        update_counts(db, job.id, {"error": str(exc) if isinstance(exc, known) else type(exc).__name__})
        db.commit()
        raise
    # 记录号写成 "r12"：后台横幅把数字值都当「已处理件数」加起来
    update_counts(db, job.id, {"total": 100, "done": 100, "record": f"r{record.id}"})
    db.commit()


def run_local_backup_job(db: Session, job: JobDTO) -> None:
    payload = dict(job.payload)
    sealed = payload.pop("sealed_passphrase", None)
    update_payload(db, job.id, payload)
    db.commit()

    def make(progress):
        if sealed is None:
            raise backups.BackupError("这个任务的口令已经清掉了，请重新生成备份")
        return backups.create_backup(
            db, get_account(db, job.account_id), tiers=set(payload["tiers"]),
            include_secrets=payload["include_secrets"],
            passphrase=decrypt(sealed, key=backups.default_paths().passphrase_key),
            keep_passphrase=payload["keep_passphrase"], progress=progress).record

    _run_reported(db, job, make)


def enqueue_remote_backup(
    db: Session, *, account_id: int, target_id: int, tiers: set[str] | None = None,
    include_secrets: bool | None = None,
) -> JobDTO:
    """同一个目标、同样内容的任务已经在排队或在跑就用那一条，不重复备份。"""
    target = storage_targets.get_target(db, account_id, target_id)   # 不存在/不是自己的就报错
    if not target.backup:
        raise storage_targets.StorageError(f"「{target.name}」没有勾选「备份到这里」")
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
    _run_reported(db, job, lambda progress: backups.create_remote_backup(
        db, get_account(db, job.account_id), int(job.payload["target_id"]), progress=progress,
        tiers=None if tiers is None else set(tiers), include_secrets=job.payload.get("include_secrets")))
