"""导入（工具栏 ＋Add 的弹框）：建一次导入 → 分块上传 → 后台分析 → 预览 → 后台入库 → 报告。

这里只有接口，编排在 `app/shell/library_import.py`，后台任务在 `app/worker/library_import_job.py`，
界面是 `library/_import_dialog.html` + `static/import.js`。

全部回 JSON；未登录回 401 加一句话，不回登录页（`fetch` 拿到一整页 HTML 没法用）。
导到哪个库由 URL 回答，而且一次导入只能经它自己那个库的地址访问。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse

from app.pages.library.guards import _require_library
from app.shell import library_import as service
from app.shell import storage_targets
from app.shell.deps import current_account, db
from app.worker.library_import_job import active_tokens, enqueue_analyse, enqueue_import
from domain.accounts import AccountDTO

router = APIRouter()

#: 弹框底部「最近的导入」列几条
RECENT = 8


def _library(slug_and_id: str, account: AccountDTO | None = Depends(current_account), session=Depends(db)) -> int:
    if account is None:
        raise HTTPException(status_code=401, detail="登录已失效，请刷新页面重新登录")
    return _require_library(session, account.id, slug_and_id)


def _draft(token: str, library_id: int = Depends(_library), account=Depends(current_account)) -> service.Draft:
    try:
        draft = service.get_draft(account.id, token)
    except service.LibraryImportError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    if draft.meta.get("library_id") != library_id:
        raise HTTPException(status_code=404, detail="这次导入不属于这个文库")
    return draft


def _refused(exc: Exception) -> HTTPException:
    return HTTPException(status_code=422, detail=str(exc))


def _status(session, draft: service.Draft, *, detail: bool = True) -> dict:
    active = draft.token in active_tokens(session, draft.account_id)
    return service.status(draft, active=active, detail=detail)


def import_panel_context(session, account_id: int) -> dict:
    """弹框里要的几个值：上限，和能选的 WebDAV 连接（「网盘」页里配过的）。"""
    return {
        "import_max_file_mb": service.MAX_FILE_BYTES // 1024 // 1024,
        "import_webdav_targets": [
            t for t in storage_targets.list_targets(session, account_id)
            if t.backend == storage_targets.BACKEND_WEBDAV],
    }


@router.get("/l/{slug_and_id}/imports")
def recent_imports(library_id: int = Depends(_library), account=Depends(current_account), session=Depends(db)):
    drafts = [d for d in service.list_drafts(account.id)
              if d.meta.get("library_id") == library_id and d.meta.get("state") != service.DRAFT]
    return [_status(session, d, detail=False) for d in drafts[:RECENT]]


@router.post("/l/{slug_and_id}/imports")
def new_import(library_id: int = Depends(_library), account=Depends(current_account)):
    return {"token": service.create_draft(account.id, library_id).token}


@router.post("/l/{slug_and_id}/imports/{token}/chunk")
def upload_chunk(
    draft: service.Draft = Depends(_draft), slot: str = Form(...), offset: int = Form(0), chunk: UploadFile = File(...),
):
    try:
        return {"received": service.append_chunk(draft.account_id, draft.token, slot, offset, chunk.file)}
    except service.ChunkOutOfOrder as exc:
        return JSONResponse({"detail": str(exc), "received": exc.received}, status_code=409)
    except service.LibraryImportError as exc:
        raise _refused(exc) from None


@router.post("/l/{slug_and_id}/imports/{token}/analyse")
def analyse(payload: Annotated[dict, Body()], draft: service.Draft = Depends(_draft), session=Depends(db)):
    try:
        service.configure(
            session, draft.account_id, draft.token, name=str(payload.get("name", "")),
            source=str(payload.get("source", service.NO_FILES)), bibs=payload.get("bibs") or [],
            text=str(payload.get("text", "")), text_format=str(payload.get("format", "bibtex")),
            manifest=payload.get("manifest"), webdav=payload.get("webdav"),
            apply_keywords=bool(payload.get("apply_keywords")), folder=str(payload.get("folder", "")))
    except (service.LibraryImportError, TypeError, ValueError, AttributeError) as exc:
        raise _refused(exc if isinstance(exc, service.LibraryImportError) else "提交的内容不完整") from None
    enqueue_analyse(session, draft.account_id, draft)
    session.flush()
    return _status(session, draft)


@router.get("/l/{slug_and_id}/imports/{token}")
def import_status(draft: service.Draft = Depends(_draft), session=Depends(db)):
    return _status(session, draft)


@router.get("/l/{slug_and_id}/imports/{token}/uploads")
def uploads(draft: service.Draft = Depends(_draft), accept_names: bool = Query(False)):
    """电脑上那个文件夹里，哪些文件真的要传。"""
    return service.needed_uploads(draft.account_id, draft.token, accept_names=accept_names)


@router.post("/l/{slug_and_id}/imports/{token}/start")
def start(payload: Annotated[dict, Body()], draft: service.Draft = Depends(_draft), session=Depends(db)):
    try:
        service.start(draft.account_id, draft.token, accept_names=bool(payload.get("accept_names")))
    except service.LibraryImportError as exc:
        raise _refused(exc) from None
    enqueue_import(session, draft.account_id, draft)
    return _status(session, draft)


@router.post("/l/{slug_and_id}/imports/{token}/resume")
def resume(draft: service.Draft = Depends(_draft), session=Depends(db)):
    if draft.token not in active_tokens(session, draft.account_id):
        try:
            service.resume(draft.account_id, draft.token)
        except service.LibraryImportError as exc:
            raise _refused(exc) from None
        enqueue_import(session, draft.account_id, draft)
    return _status(session, draft)


@router.post("/l/{slug_and_id}/imports/{token}/cancel")
def cancel(draft: service.Draft = Depends(_draft), session=Depends(db)):
    service.request_cancel(draft.account_id, draft.token)
    return _status(session, draft)


@router.post("/l/{slug_and_id}/imports/{token}/seen")
def seen(draft: service.Draft = Depends(_draft)):
    service.mark_seen(draft.account_id, draft.token)
    return {"ok": True}


@router.post("/l/{slug_and_id}/imports/{token}/discard")
def discard(draft: service.Draft = Depends(_draft), session=Depends(db)):
    if draft.token in active_tokens(session, draft.account_id):
        raise HTTPException(status_code=422, detail="正在跑，先取消再删除")
    service.remove(draft)
    return {"ok": True}
