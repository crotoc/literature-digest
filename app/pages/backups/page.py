"""设置页的「备份与迁移」tab（`/backups`）：创建备份、备份记录（下载 / 查看口令 / 删除）、导入。

不进顶部导航；外框和左菜单用 `app/shell/settings_tabs` + `settings_layout.html`。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from app.shell import attachment_sync, storage_targets
from app.shell import backups as service
from app.shell.deps import current_account, db
from app.shell.migration import AccountScopeError, MigrationError
from app.shell.settings_tabs import menu_context
from app.shell.templating import templates
from app.worker.attachment_job import JOB_KIND_ATTACHMENT_SYNC, enqueue_attachment_sync
from app.worker.backup_job import (
    JOB_KIND_LOCAL_BACKUP,
    JOB_KIND_REMOTE_BACKUP,
    enqueue_local_backup,
    enqueue_remote_backup,
)
from caps.sealedstream import SealedStreamError
from domain.accounts import AccountDTO
from domain.backups import BackupNotFound, RevealLocked, get_record, list_records, note_download
from domain.jobs import TERMINAL_STATUSES, list_jobs

router = APIRouter()
nav = None  # 设置页里的一个 tab，不单独进导航

TIER_LABELS = {
    "settings": "设置（AI 连接、推送、模板、研究意图、定时任务）",
    "library": "文献库数据（文献、标签、文件夹、笔记、点评、聊天记录）",
    "files": "文献文件（PDF 等附件，体积最大）",
}


RECENT = timedelta(minutes=10)          # 跑完的任务在备份记录里还提示多久


def _records_context(session, account: AccountDTO) -> dict:
    """备份记录那张卡片要的东西：记录、没跑完和刚失败的任务、刚完成的记录号。"""
    since = datetime.now(UTC).replace(tzinfo=None) - RECENT
    names = {t.id: t.name for t in storage_targets.list_targets(session, account.id)}
    tasks, fresh, active = [], set(), False
    for kind in (JOB_KIND_LOCAL_BACKUP, JOB_KIND_REMOTE_BACKUP):
        for job in list_jobs(session, account_id=account.id, kind=kind):
            running = job.status not in TERMINAL_STATUSES
            if not running and (job.finished_at is None or job.finished_at.replace(tzinfo=None) < since):
                continue
            active = active or running
            if job.status == "succeeded":
                fresh.add(str(job.counts.get("record", "")).removeprefix("r"))
                continue
            tasks.append({
                "created_at": job.created_at, "status": job.status, "tiers": job.payload.get("tiers"),
                "target": names.get(job.payload.get("target_id"), "") if kind == JOB_KIND_REMOTE_BACKUP else "",
                "stage": job.counts.get("stage", ""), "percent": job.counts.get("done", 0),
                "error": job.counts.get("error") or ("后台进程中断了" if job.status == "failed" else "")})
    tasks.sort(key=lambda task: task["created_at"], reverse=True)
    return {"records": list_records(session, account_id=account.id), "tasks": tasks,
            "fresh_records": fresh, "tasks_active": active}


def _attachment_status(session, account: AccountDTO) -> dict | None:
    """存附件的那个网盘传到哪了。没指定就 None。"""
    target = storage_targets.attachment_target(session, account.id)
    if target is None:
        return None
    done, total = attachment_sync.status(session, account.id)
    jobs = list_jobs(session, account_id=account.id, kind=JOB_KIND_ATTACHMENT_SYNC)
    last = max(jobs, key=lambda j: j.id, default=None)
    return {"done": done, "total": total, "running": bool(last and last.status in ("queued", "running")),
            "error": (last.counts or {}).get("error", "") if last else "",
            "missing": (last.counts or {}).get("missing", 0) if last else 0,
            "changed": (last.counts or {}).get("changed", 0) if last else 0}


def _render(request: Request, session, account: AccountDTO, **extra) -> HTMLResponse:
    context = {
        **menu_context("backups"), **_records_context(session, account),
        "tier_labels": TIER_LABELS, "uploads": service.list_uploads(account.id),
        "created": None, "revealed": None, "message": None, "error": None,
        "preview": None, "retry_token": "", "imported_parts": set(),
        "large_upload_bytes": service.LARGE_UPLOAD_BYTES, "free_bytes": service.free_bytes(),
        "targets": storage_targets.list_targets(session, account.id), "new_target": None,
        "attachment_status": _attachment_status(session, account),
        "frequencies": storage_targets.FREQUENCIES, "default_folder": storage_targets.DEFAULT_FOLDER,
        "default_keep": storage_targets.DEFAULT_KEEP,
    }
    context.update(extra)
    return templates.TemplateResponse(request, "backups/index.html", context)


def _message_for(exc: Exception) -> str:
    if isinstance(exc, MigrationError | AccountScopeError | service.BackupError | SealedStreamError
                  | storage_targets.StorageError):
        return str(exc)
    raise exc


@router.get("/backups", response_class=HTMLResponse)
def backups_page(request: Request, account: AccountDTO | None = Depends(current_account), session=Depends(db)):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    return _render(request, session, account)


@router.get("/backups/records", response_class=HTMLResponse)
def records_fragment(request: Request, account: AccountDTO | None = Depends(current_account), session=Depends(db)):
    """页面轮询用：只有「备份记录」那张卡片。"""
    if account is None:
        return HTMLResponse("请先登录", status_code=401)
    return templates.TemplateResponse(request, "backups/_records.html",
                                      {**_records_context(session, account), "revealed": None})


@router.post("/backups/create", response_class=HTMLResponse)
def create_backup_route(
    request: Request,
    tier_settings: str = Form(""), tier_library: str = Form(""), tier_files: str = Form(""),
    include_secrets: str = Form(""), passphrase_mode: str = Form("auto"), own_passphrase: str = Form(""),
    destination: int = Form(0),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    tiers = {t for t, on in (("settings", tier_settings), ("library", tier_library), ("files", tier_files)) if on}
    if destination:                       # 存到网盘：后台打包上传，口令用那个网盘的
        def queue():
            if passphrase_mode == "own":
                raise storage_targets.StorageError("存到网盘时用那个网盘的固定口令，请不要选「我自己定」")
            target = storage_targets.get_target(session, account.id, destination)
            enqueue_remote_backup(session, account_id=account.id, target_id=destination, tiers=tiers,
                                  include_secrets=bool(include_secrets))
            return {"message": f"已排队备份到「{target.name}」，进度看下面的备份记录。"}

        return _target_action(request, session, account, queue)
    try:
        _job, generated = enqueue_local_backup(
            session, account_id=account.id, tiers=tiers, include_secrets=bool(include_secrets),
            passphrase=own_passphrase.strip() if passphrase_mode == "own" else None)
    except Exception as exc:  # noqa: BLE001 — 只把已知的业务错误转成提示，其余原样抛
        session.rollback()
        return _render(request, session, account, error=_message_for(exc))
    session.commit()
    message = "已开始在后台备份，进度看下面的备份记录。" + ("请现在就把口令另存一份。" if generated else "")
    return _render(request, session, account, created={"passphrase": generated}, message=message)


@router.get("/backups/{record_id}/download")
def download_route(record_id: int, request: Request, account: AccountDTO | None = Depends(current_account),
                   session=Depends(db)):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        record = get_record(session, account_id=account.id, record_id=record_id)
        if record.storage == "remote":
            chunks = service.remote_chunks(session, account.id, record)
        else:
            path = service.local_file(record)
    except BackupNotFound:
        return RedirectResponse("/backups", status_code=303)
    except service.BackupError as exc:
        return _render(request, session, account, error=str(exc))
    note_download(session, account_id=account.id, record_id=record_id)
    session.commit()
    if record.storage == "remote":
        return StreamingResponse(chunks, media_type="application/octet-stream", headers={
            "Content-Disposition": f'attachment; filename="{record.filename}"',
            "Content-Length": str(record.size_bytes)})
    return FileResponse(path, media_type="application/octet-stream", filename=record.filename)


@router.post("/backups/{record_id}/reveal", response_class=HTMLResponse)
def reveal_route(
    record_id: int, request: Request, password: str = Form(""),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        passphrase = service.reveal(session, account, record_id, password)
    except BackupNotFound:
        return RedirectResponse("/backups", status_code=303)
    except RevealLocked as locked:
        return _render(request, session, account, error=f"输错次数太多，已锁定到 {locked.until:%H:%M}（UTC）后再试。")
    except service.BadPassword as bad:
        return _render(request, session, account, error=str(bad))
    session.commit()
    return _render(request, session, account, revealed={"id": record_id, "passphrase": passphrase})


@router.post("/backups/{record_id}/delete")
def delete_route(record_id: int, request: Request, account: AccountDTO | None = Depends(current_account),
                 session=Depends(db)):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        service.delete_backup(session, account.id, record_id)
    except BackupNotFound:
        pass
    except service.BackupError as exc:
        return _render(request, session, account, error=str(exc))
    return RedirectResponse("/backups", status_code=303)


# ── 网盘（存储目标） ──────────────────────────────────────────────────

def _target_key() -> str:
    return service.default_paths().secret_key


def _target_action(request: Request, session, account: AccountDTO, action) -> HTMLResponse:
    """跑一个存储目标操作；`action` 返回给页面的附加内容。出错回滚并显示原因。"""
    try:
        extra = action()
    except storage_targets.StorageError as exc:
        session.rollback()
        return _render(request, session, account, error=str(exc))
    session.commit()
    return _render(request, session, account, **extra)


@router.post("/backups/targets", response_class=HTMLResponse)
def add_target_route(
    request: Request, name: str = Form(""), url: str = Form(""), username: str = Form(""),
    password: str = Form(""), folder: str = Form(""), tiers: list[str] = Form([]),
    include_secrets: str = Form(""), keep: int = Form(storage_targets.DEFAULT_KEEP), frequency: str = Form(""),
    hour: int = Form(3), passphrase: str = Form(""),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def add():
        target, generated = storage_targets.create_target(
            session, account.id, name=name, url=url, username=username, password=password, folder=folder,
            tiers=set(tiers), include_secrets=bool(include_secrets), keep=keep, frequency=frequency, hour=hour,
            passphrase=passphrase, secret_key=_target_key())
        return {"new_target": {"name": target.name, "passphrase": generated},
                "message": f"已连接「{target.name}」。" + ("请现在就把下面的口令另存一份。" if generated else "")}

    return _target_action(request, session, account, add)


@router.post("/backups/targets/{target_id}/update", response_class=HTMLResponse)
def update_target_route(
    request: Request, target_id: int, tiers: list[str] = Form([]), include_secrets: str = Form(""),
    keep: int = Form(storage_targets.DEFAULT_KEEP), frequency: str = Form(""), hour: int = Form(3),
    password: str = Form(""), passphrase: str = Form(""),
    name: str | None = Form(None), url: str | None = Form(None), username: str | None = Form(None),
    folder: str | None = Form(None),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def update():
        target = storage_targets.update_target(
            session, account.id, target_id, tiers=set(tiers), include_secrets=bool(include_secrets), keep=keep,
            frequency=frequency, hour=hour, password=password, passphrase=passphrase, secret_key=_target_key(),
            name=name, url=url, username=username, folder=folder)
        return {"message": f"「{target.name}」的设置已保存。"}

    return _target_action(request, session, account, update)


@router.post("/backups/targets/{target_id}/test", response_class=HTMLResponse)
def test_target_route(
    request: Request, target_id: int,
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def test():
        ok, message = storage_targets.check_target(session, account.id, target_id, secret_key=_target_key())
        return {"message": message} if ok else {"error": message}

    return _target_action(request, session, account, test)


@router.post("/backups/targets/{target_id}/run", response_class=HTMLResponse)
def run_target_route(
    request: Request, target_id: int,
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def run():
        enqueue_remote_backup(session, account_id=account.id, target_id=target_id)
        return {"message": "已排队，进度看下面的备份记录。"}

    return _target_action(request, session, account, run)


@router.post("/backups/targets/{target_id}/attachments", response_class=HTMLResponse)
def attachments_target_route(
    request: Request, target_id: int, on: str = Form(""),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def toggle():
        target = storage_targets.set_attachments(session, account.id, target_id, bool(on))
        if not on:
            return {"message": "已停止往网盘传附件。已经传上去的文件不动。"}
        enqueue_attachment_sync(session, account_id=account.id, verify=True)
        return {"message": f"附件会存到「{target.name}」，已开始传。服务器上的副本暂时保留。"}

    return _target_action(request, session, account, toggle)


@router.post("/backups/targets/{target_id}/delete", response_class=HTMLResponse)
def delete_target_route(
    request: Request, target_id: int,
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def remove():
        storage_targets.remove_target(session, account.id, target_id)
        return {"message": "已删除这个存储目标。网盘上已经备份的文件没有动。"}

    return _target_action(request, session, account, remove)


@router.post("/backups/import/chunk")
def import_chunk_route(
    chunk: UploadFile = File(...), token: str = Form(""), offset: int = Form(0), name: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
):
    if account is None:
        return JSONResponse({"error": "登录已失效，请刷新页面重新登录"}, status_code=401)
    try:
        token, received = service.append_chunk(account.id, token, offset, chunk.file, name=name)
    except service.ChunkOutOfOrder as exc:
        return JSONResponse({"error": str(exc), "received": exc.received}, status_code=409)
    except service.BackupError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"token": token, "received": received})


@router.post("/backups/import/discard")
def import_discard_route(token: str = Form(""), account: AccountDTO | None = Depends(current_account)):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        service.discard_upload(account.id, token)
    except service.BackupError:
        pass                                    # 已经不在了
    return RedirectResponse("/backups", status_code=303)


@router.post("/backups/import/preview", response_class=HTMLResponse)
def import_preview_route(
    request: Request, file: UploadFile | None = File(None), token: str = Form(""), passphrase: str = Form(""),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        if not token:                       # 浏览器没开脚本时整个文件直接传
            if file is None:
                raise service.BackupError("请选择备份文件")
            token = service.stage_upload(account.id, file.file, name=file.filename or "")
        report = service.import_staged(session, account.id, token, passphrase.strip(), dry_run=True)
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        # 文件已经传上来了：留着凭据，改口令重试，不用重传
        return _render(request, session, account, error=_message_for(exc), retry_token=token)
    return _render(request, session, account, preview={
        "pending": True, "token": token, "record_id": 0, "report": report, "need_passphrase": True})


@router.post("/backups/{record_id}/import/preview", response_class=HTMLResponse)
def record_preview_route(
    request: Request, record_id: int, passphrase: str = Form(""),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    """记录里的备份再导入：系统存着口令的不用输。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        report = service.import_record(session, account.id, record_id, passphrase.strip(), dry_run=True)
        record = get_record(session, account_id=account.id, record_id=record_id)
    except BackupNotFound:
        return _render(request, session, account, error="找不到这份备份")
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        return _render(request, session, account, error=_message_for(exc))
    return _render(request, session, account, preview={
        "pending": True, "record_id": record_id, "token": "", "report": report,
        "need_passphrase": not record.has_stored_passphrase})


@router.post("/backups/import/confirm", response_class=HTMLResponse)
def import_confirm_route(
    request: Request, token: str = Form(""), passphrase: str = Form(""), parts: list[str] = Form([]),
    record_id: int = Form(0), library_ids: list[int] = Form([]), library_names: list[str] = Form([]),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    new_names = dict(zip(library_ids, library_names, strict=False))
    try:
        if not parts:
            raise service.BackupError("请至少勾选一项要导入的内容")
        if record_id:
            report = service.import_record(session, account.id, record_id, passphrase.strip(), dry_run=False,
                                           only=set(parts), new_names=new_names)
        else:
            report = service.import_staged(session, account.id, token, passphrase.strip(), dry_run=False,
                                           only=set(parts), new_names=new_names)
        session.commit()
    except BackupNotFound:
        return _render(request, session, account, error="找不到这份备份")
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        return _render(request, session, account, error=_message_for(exc), retry_token=token)
    return _render(request, session, account, message="导入完成。",
                   preview={"pending": False, "report": report}, imported_parts=set(parts))
