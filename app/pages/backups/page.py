"""设置页的「备份与迁移」tab（`/backups`）：创建备份、备份记录（下载 / 查看口令 / 删除）、导入。

不进顶部导航；外框和左菜单用 `app/shell/settings_tabs` + `settings_layout.html`。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from app.shell import backups as service
from app.shell.deps import current_account, db
from app.shell.migration import AccountScopeError, MigrationError
from app.shell.settings_tabs import menu_context
from app.shell.templating import templates
from caps.sealedstream import SealedStreamError
from domain.accounts import AccountDTO
from domain.backups import BackupNotFound, RevealLocked, get_record, list_records, note_download

router = APIRouter()
nav = None  # 设置页里的一个 tab，不单独进导航

TIER_LABELS = {
    "settings": "设置（AI 连接、推送、模板、研究意图、定时任务）",
    "library": "文献库数据（文献、标签、文件夹、笔记、点评、聊天记录）",
    "files": "文献文件（PDF 等附件，体积最大）",
}


def _render(request: Request, session, account: AccountDTO, **extra) -> HTMLResponse:
    context = {
        **menu_context("backups"), "records": list_records(session, account_id=account.id),
        "tier_labels": TIER_LABELS, "uploads": service.list_uploads(account.id),
        "created": None, "revealed": None, "message": None, "error": None,
        "preview": None, "retry_token": "", "imported_parts": set(),
        "large_upload_bytes": service.LARGE_UPLOAD_BYTES, "free_bytes": service.free_bytes(),
    }
    context.update(extra)
    return templates.TemplateResponse(request, "backups/index.html", context)


def _message_for(exc: Exception) -> str:
    if isinstance(exc, MigrationError | AccountScopeError | service.BackupError | SealedStreamError):
        return str(exc)
    raise exc


@router.get("/backups", response_class=HTMLResponse)
def backups_page(request: Request, account: AccountDTO | None = Depends(current_account), session=Depends(db)):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    return _render(request, session, account)


@router.post("/backups/create", response_class=HTMLResponse)
def create_backup_route(
    request: Request,
    tier_settings: str = Form(""), tier_library: str = Form(""), tier_files: str = Form(""),
    include_secrets: str = Form(""), passphrase_mode: str = Form("auto"), own_passphrase: str = Form(""),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    tiers = {t for t, on in (("settings", tier_settings), ("library", tier_library), ("files", tier_files)) if on}
    try:
        created = service.create_backup(
            session, account, tiers=tiers, include_secrets=bool(include_secrets),
            passphrase=own_passphrase.strip() if passphrase_mode == "own" else None)
    except Exception as exc:  # noqa: BLE001 — 只把已知的业务错误转成提示，其余原样抛
        session.rollback()
        return _render(request, session, account, error=_message_for(exc))
    session.commit()
    return _render(request, session, account, created=created,
                   message="备份已生成。" + ("请现在就把下面的口令另存一份。" if created.passphrase else ""))


@router.get("/backups/{record_id}/download")
def download_route(record_id: int, account: AccountDTO | None = Depends(current_account), session=Depends(db)):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        record = get_record(session, account_id=account.id, record_id=record_id)
        path = service.local_file(record)
    except (BackupNotFound, service.BackupError):
        return RedirectResponse("/backups", status_code=303)
    note_download(session, account_id=account.id, record_id=record_id)
    session.commit()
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
def delete_route(record_id: int, account: AccountDTO | None = Depends(current_account), session=Depends(db)):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        service.delete_backup(session, account.id, record_id)
    except BackupNotFound:
        pass
    return RedirectResponse("/backups", status_code=303)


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
