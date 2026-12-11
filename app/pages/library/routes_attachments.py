"""附件：单文件上传、整目录批量上传、下载、内嵌查看、删除、设为主附件。

字节流一律走 `app/shell/files.blob_response`（定长分块 + Content-Length +
Range）——直接把文件对象交给 StreamingResponse 会按**行**迭代，30 MB 的 PDF
要 58 秒（§12.1）。
"""

from __future__ import annotations

from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse

from app.pages.library.guards import (
    _require_attachment_in_library,
    _require_library,
    _require_work_in_library,
)
from app.pages.library.state import ListState, _back_to_list, _back_to_list_with_error, list_state
from app.shell.attachment_annotate import AnnotateConflict, AnnotateRejected, replace_content
from app.shell.attachment_fetch import AttachmentUnavailable, ensure_local
from app.shell.backups import default_paths
from app.shell.deps import blob_store, current_account, db
from app.shell.files import blob_response
from domain.accounts import AccountDTO
from domain.attachments import set_main_attachment
from features.pdf_reading import NotViewable, open_for_view
from features.uploading import (
    FilenameConflict,
    UploadInput,
    UploadRejected,
    download_attachment,
    remove_attachment,
    resolve_naming_template,
    upload_batch,
    upload_file,
)

router = APIRouter()


def _fetch_or_404(session, account, attachment, store) -> None:
    """服务器上没有这个附件的字节时，先从网盘取回来；取不回来给用户一句人话。"""
    try:
        ensure_local(session, account.id, attachment, blob_store=store, secret_key=default_paths().secret_key)
    except AttachmentUnavailable as error:
        raise HTTPException(status_code=404, detail=str(error)) from None


@router.post("/l/{slug_and_id}/works/{work_id}/attachments/upload")
def upload_attachment_route(
    slug_and_id: str,
    work_id: int,
    file: UploadFile,
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    store=Depends(blob_store),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)

    if not file.filename:
        return _back_to_list_with_error(
            slug_and_id, state, error="没有选择文件"
        )

    try:
        upload_file(
            session,
            library_id=library_id,
            work_id=work_id,
            filename=file.filename,
            content=file.file,
            blob_store=store,
            naming_template=resolve_naming_template(session, account_id=account.id),
        )
    except (UploadRejected, FilenameConflict) as error:
        return _back_to_list_with_error(
            slug_and_id, state, error=error.message
        )
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/works/{work_id}/attachments/upload-batch")
def upload_attachment_batch_route(
    slug_and_id: str,
    work_id: int,
    files: list[UploadFile] = [],
    rel_paths: list[str] = Form([]),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    store=Depends(blob_store),
):
    """整目录批量上传（`<input webkitdirectory>`）——保留目录相对路径，
    接 `features.uploading.upload_batch`（已经按"瞬时批量"规则做好了父
    job + 每个文件独立成败，一个坏文件不影响其它文件继续上传）。

    `rel_paths` 是页面 JS 读每个 `file.webkitRelativePath` 后，和 `files`
    按同样的顺序逐个 `append` 进同一个 FormData 的并行数组——浏览器按
    append 顺序排列同名字段，两个数组天然按下标对齐，所以先 `zip` 再按
    `filename` 过滤掉空文件项，不会错位。单文件上传路由的"没有选文件"
    判断（`error.message`）以及按库校验 work_id 的 `_require_work_in_library`
    都是同一套，这条路由只是把 `upload_file` 换成接收一批 `UploadInput`
    的 `upload_batch`，内部每个文件的 `UploadRejected`/`FilenameConflict`
    已经被 `upload_batch` 自己接住记成失败项，不会抛到这一层。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)

    padded_rel_paths = rel_paths + [""] * max(0, len(files) - len(rel_paths))
    items = [
        UploadInput(filename=file.filename, content=file.file, rel_path=(rel_path or None))
        for file, rel_path in zip(files, padded_rel_paths, strict=False)
        if file.filename
    ]
    if not items:
        return _back_to_list_with_error(
            slug_and_id, state, error="没有选择任何文件"
        )

    result = upload_batch(
        session, account_id=account.id, library_id=library_id, work_id=work_id,
        files=items, blob_store=store,
        naming_template=resolve_naming_template(session, account_id=account.id),
    )
    failed = sum(1 for outcome in result.outcomes if outcome.status == "failed")
    if failed:
        done = len(result.outcomes) - failed
        return _back_to_list_with_error(
            slug_and_id, state,
            error=f"批量上传完成：{done} 个文件成功，{failed} 个失败",
        )
    return _back_to_list(slug_and_id, state)


@router.get("/l/{slug_and_id}/works/{work_id}/attachments/{attachment_id}/download")
def download_attachment_route(
    request: Request,
    slug_and_id: str,
    work_id: int,
    attachment_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    store=Depends(blob_store),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)
    attachment = _require_attachment_in_library(session, library_id, attachment_id)

    _fetch_or_404(session, account, attachment, store)
    _, stream = download_attachment(session, attachment_id, blob_store=store)
    # 分块 + Content-Length + Range 全在 `app/shell/files.blob_response` 里，
    # 别退回 `StreamingResponse(stream)`——那样会按"行"迭代二进制文件，
    # 30 MB 的 PDF 要 58 秒（原因写在那个模块的文档字符串里）。
    return blob_response(
        request,
        stream,
        size=attachment.size,
        filename=attachment.filename,
        content_type=attachment.content_type,
        inline=False,
    )


@router.post("/l/{slug_and_id}/works/{work_id}/attachments/{attachment_id}/delete")
def delete_attachment_route(
    slug_and_id: str,
    work_id: int,
    attachment_id: int,
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    store=Depends(blob_store),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)
    _require_attachment_in_library(session, library_id, attachment_id)

    remove_attachment(session, attachment_id, blob_store=store)
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/works/{work_id}/attachments/{attachment_id}/set-main")
def set_main_attachment_route(
    slug_and_id: str,
    work_id: int,
    attachment_id: int,
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)
    _require_attachment_in_library(session, library_id, attachment_id)

    set_main_attachment(session, attachment_id)
    return _back_to_list(slug_and_id, state)


@router.get("/l/{slug_and_id}/works/{work_id}/attachments/{attachment_id}/view")
def view_attachment_route(
    request: Request,
    slug_and_id: str,
    work_id: int,
    attachment_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    store=Depends(blob_store),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)
    attachment = _require_attachment_in_library(session, library_id, attachment_id)

    _fetch_or_404(session, account, attachment, store)
    try:
        _, stream = open_for_view(session, attachment_id, blob_store=store)
    except NotViewable:
        raise HTTPException(status_code=415, detail="这个附件的类型不支持在线查看") from None
    # 在线查看尤其需要 Range：Chrome 的 PDF 阅读器是先取尾部 xref 再按页取的，
    # 服务端不认 Range 就只能整本拉完才渲染。
    return blob_response(
        request,
        stream,
        size=attachment.size,
        filename=attachment.filename,
        content_type=attachment.content_type,
        inline=True,
    )


@router.get("/l/{slug_and_id}/works/{work_id}/attachments/{attachment_id}/annotate")
def annotate_attachment_route(
    slug_and_id: str,
    work_id: int,
    attachment_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """打开带批注功能的阅读器。批注写进 PDF 本身，保存时由下面的 `annotated` 接口换掉附件内容。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)
    attachment = _require_attachment_in_library(session, library_id, attachment_id)
    if attachment.content_type != "application/pdf":
        raise HTTPException(status_code=415, detail="只有 PDF 可以批注")
    base = quote(f"/l/{slug_and_id}/works/{work_id}/attachments/{attachment_id}")
    query = urlencode({"file": f"{base}/view", "saveUrl": f"{base}/annotated", "base": attachment.digest})
    return RedirectResponse(f"/static/pdfjs/web/viewer.html?{query}", status_code=303)


@router.post("/l/{slug_and_id}/works/{work_id}/attachments/{attachment_id}/annotated")
def save_annotated_route(
    slug_and_id: str,
    work_id: int,
    attachment_id: int,
    file: UploadFile,
    base_digest: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    store=Depends(blob_store),
):
    if account is None:
        raise HTTPException(status_code=401, detail="请先登录")
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)
    _require_attachment_in_library(session, library_id, attachment_id)
    try:
        saved = replace_content(
            session, account.id, attachment_id, file.file, base_digest=base_digest, blob_store=store,
            secret_key=default_paths().secret_key)
    except AnnotateConflict as error:
        return JSONResponse({"detail": str(error)}, status_code=409)
    except AnnotateRejected as error:
        return JSONResponse({"detail": str(error)}, status_code=415)
    return {"digest": saved.attachment.digest, "size": saved.attachment.size, "changed": saved.changed,
            "warning": saved.warning}
