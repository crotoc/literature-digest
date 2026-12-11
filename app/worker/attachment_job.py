"""「附件传到网盘」的后台任务：页面上点「立即同步」，或每十分钟看一眼有没有没传的。"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.shell import attachment_evict, attachment_sync, backups, storage_targets
from app.shell.deps import blob_store
from domain.jobs import JobDTO, create_job, get_job, list_jobs, transition, update_counts, update_payload
from domain.schedules import list_due_schedules, mark_run

JOB_KIND_ATTACHMENT_SYNC = "attachment_sync"
JOB_KIND_ATTACHMENT_MOVE = "attachment_move"
JOB_KIND_ATTACHMENT_TIDY = "attachment_tidy"
JOB_KIND_ATTACHMENT_MIGRATE = "attachment_migrate"
JOB_KIND_ATTACHMENT_CHECK = "attachment_check"
ATTACHMENT_SYNC_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}
ATTACHMENT_MOVE_TRANSITIONS = ATTACHMENT_SYNC_TRANSITIONS
ATTACHMENT_TIDY_TRANSITIONS = ATTACHMENT_SYNC_TRANSITIONS
ATTACHMENT_MIGRATE_TRANSITIONS = ATTACHMENT_SYNC_TRANSITIONS
ATTACHMENT_CHECK_TRANSITIONS = ATTACHMENT_SYNC_TRANSITIONS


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
    freed = attachment_evict.evict(db, job.account_id, blob_store=blob_store())
    if freed.freed:
        counts["freed"] = freed.freed
    if result.error:
        counts["error"] = result.error
    update_counts(db, job.id, counts)
    db.commit()
    if result.failed:
        raise storage_targets.StorageError(result.error or "有附件没传上去")


def enqueue_attachment_move(db: Session, *, account_id: int) -> JobDTO:
    """附件文件夹改了之后，把旧文件夹里的文件在网盘内部搬过去。已经有一个在排队或跑就沿用它。"""
    for state in ("queued", "running"):
        for job in list_jobs(db, account_id=account_id, kind=JOB_KIND_ATTACHMENT_MOVE, status=state):
            return job
    return create_job(db, account_id=account_id, kind=JOB_KIND_ATTACHMENT_MOVE, payload={})


def run_attachment_move_job(db: Session, job: JobDTO) -> None:
    def report(result) -> None:
        update_counts(db, job.id, {"total": result.total, "done": result.moved + result.already})
        db.commit()

    try:
        result = attachment_sync.relocate(
            db, job.account_id, secret_key=backups.default_paths().secret_key, progress=report)
    except storage_targets.StorageError as exc:
        update_counts(db, job.id, {"error": str(exc)})
        db.commit()
        raise
    counts = {"total": result.total, "done": result.moved + result.already, "moved": result.moved,
              "missing": result.missing, "conflict": result.conflict, "failed": result.failed}
    if result.error:
        counts["error"] = result.error
    update_counts(db, job.id, counts)
    db.commit()
    if result.failed or result.conflict:
        raise storage_targets.StorageError(
            result.error or f"有 {result.conflict} 个文件在新位置已经有一个大小不同的文件，没有覆盖")


def enqueue_attachment_tidy(db: Session, *, account_id: int) -> JobDTO:
    """按现在的命名规则整理网盘上的文件名。已经有一个在排队或跑就沿用它。"""
    for state in ("queued", "running"):
        for job in list_jobs(db, account_id=account_id, kind=JOB_KIND_ATTACHMENT_TIDY, status=state):
            return job
    return create_job(db, account_id=account_id, kind=JOB_KIND_ATTACHMENT_TIDY, payload={})


def run_attachment_tidy_job(db: Session, job: JobDTO) -> None:
    def report(result) -> None:
        update_counts(db, job.id, {"total": result.total, "done": result.moved + result.same})
        db.commit()

    try:
        result = attachment_sync.tidy(
            db, job.account_id, secret_key=backups.default_paths().secret_key, progress=report)
    except storage_targets.StorageError as exc:
        update_counts(db, job.id, {"error": str(exc)})
        db.commit()
        raise
    counts = {"total": result.total, "done": result.moved + result.same, "moved": result.moved,
              "missing": result.missing, "failed": result.failed}
    if result.error:
        counts["error"] = result.error
    update_counts(db, job.id, counts)
    db.commit()
    if result.failed:
        raise storage_targets.StorageError(result.error or "有文件没改成名")


def enqueue_attachment_migrate(db: Session, *, account_id: int, dest_id: int) -> JobDTO:
    """把附件整个复制到另一个网盘。已经有一个在排队或跑就沿用它。"""
    for state in ("queued", "running"):
        for job in list_jobs(db, account_id=account_id, kind=JOB_KIND_ATTACHMENT_MIGRATE, status=state):
            return job
    return create_job(db, account_id=account_id, kind=JOB_KIND_ATTACHMENT_MIGRATE, payload={"dest_id": dest_id})


def run_attachment_migrate_job(db: Session, job: JobDTO) -> None:
    def report(result) -> None:
        update_counts(db, job.id, {"total": result.total, "done": result.copied + result.already})
        db.commit()

    def stop_requested() -> bool:
        db.commit()          # 结束上一个读事务，才看得到网页刚写进去的「取消」
        return bool(get_job(db, job.id).payload.get("cancel"))

    try:
        result = attachment_sync.migrate(
            db, job.account_id, int(job.payload["dest_id"]), secret_key=backups.default_paths().secret_key,
            blob_store=blob_store(), progress=report, should_stop=stop_requested)
    except storage_targets.StorageError as exc:
        update_counts(db, job.id, {"error": str(exc)})
        db.commit()
        raise
    counts = {"total": result.total, "done": result.copied + result.already, "copied": result.copied,
              "missing": result.missing, "conflict": result.conflict, "failed": result.failed}
    if result.cancelled:
        counts["error"] = (f"已取消迁移：已复制 {result.copied + result.already} 个，留在新网盘上；"
                           "附件仍存在原网盘，没有切换。")
    elif result.error:
        counts["error"] = result.error
    update_counts(db, job.id, counts)
    db.commit()
    if result.cancelled:
        raise storage_targets.StorageError(counts["error"])
    if not result.switched:
        raise storage_targets.StorageError(
            result.error or f"没有切换：缺失 {result.missing} 个、新网盘上有大小不同的文件 {result.conflict} 个")


def request_cancel_migrate(db: Session, *, account_id: int) -> bool:
    """取消迁移：排队中的直接取消；正在跑的做个记号，worker 在复制下一个文件前看到就停（几秒内）。"""
    for job in list_jobs(db, account_id=account_id, kind=JOB_KIND_ATTACHMENT_MIGRATE, status="queued"):
        transition(db, job.id, "cancelled", reason="用户取消", allowed={"queued": {"cancelled"}})
        return True
    for job in list_jobs(db, account_id=account_id, kind=JOB_KIND_ATTACHMENT_MIGRATE, status="running"):
        update_payload(db, job.id, {**job.payload, "cancel": True})
        return True
    return False


def enqueue_attachment_check(db: Session, *, account_id: int, accept_changed: bool = False) -> JobDTO:
    """核对网盘上的文件和记录，把挪走/改名的按内容找回。`accept_changed`：接受网盘上被改过的新版本。"""
    for state in ("queued", "running"):
        for job in list_jobs(db, account_id=account_id, kind=JOB_KIND_ATTACHMENT_CHECK, status=state):
            return job
    return create_job(db, account_id=account_id, kind=JOB_KIND_ATTACHMENT_CHECK,
                      payload={"accept_changed": accept_changed})


def run_attachment_check_job(db: Session, job: JobDTO) -> None:
    try:
        result = attachment_sync.check_index(
            db, job.account_id, secret_key=backups.default_paths().secret_key, blob_store=blob_store(),
            accept_changed=bool(job.payload.get("accept_changed")))
    except storage_targets.StorageError as exc:
        update_counts(db, job.id, {"error": str(exc)})
        db.commit()
        raise
    counts = {"total": result.total, "done": result.ok + result.refound + result.accepted, "ok": result.ok,
              "refound": result.refound, "changed": len(result.changed), "missing": result.missing,
              "lost": result.lost, "accepted": result.accepted, "failed": result.failed}
    if result.error:
        counts["error"] = result.error
    update_counts(db, job.id, counts)
    db.commit()
    if result.failed:
        raise storage_targets.StorageError(result.error or "核对时有文件出错")
