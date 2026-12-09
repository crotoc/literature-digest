"""app/pages/shared：公开分享页——**全站唯一一个不需要登录的内容页**。

它只做两件事：把 URL 里的令牌交给 `features/sharing`，把拿回来的 DTO
渲染出去。**它自己不碰任何 `domain.*`**，这是刻意的：两个权限开关
（附件/笔记）的执行点只有 `features/sharing` 一处，页面层没有机会漏掉
其中一个（理由写在那个模块的 README 里）。

这一页的几条规矩，都是"没有登录这道闸"带来的：

- **一切异常都回 404，不解释原因。** 令牌不存在、已撤销、附件不在这条
  链接里、开关是关的——对外必须是同一个回答。区分开的话，任何人都能拿
  一堆令牌来探测哪些曾经存在过。
- **不进导航**（`nav = None`），模板也不继承站内导航：收件人不是这个站
  的用户，给他一排点不动的链接只会让人以为要注册。
- **`noindex`**：这是一条"知道地址的人能看"的链接，不是一个希望被搜到的
  页面。搜索引擎把它收录了，"私密链接"这四个字就没有意义了。
- **附件默认当下载发，只有 PDF 允许内嵌**。白名单直接用
  `features/pdf_reading.VIEWABLE_CONTENT_TYPES`，不在这里另写一份。
  任何人都能上传的 HTML/SVG 如果以 inline 发在我们自己的域名下，就是一个
  存储型 XSS；再加 `X-Content-Type-Options: nosniff` 挡住浏览器自己猜类型。
- **导出不是新的权限面**：它吐出来的东西，收件人本来就能在页面上看到、
  一个一个点开下载。所以它只要跟着同样的两个开关走（关掉附件就不给 ZIP、
  关掉笔记就不写 RIS 的 N1），不需要另一套判断。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from app.shell.attachment_fetch import AttachmentUnavailable, ensure_local, ensure_works_local
from app.shell.backups import default_paths
from app.shell.deps import blob_store, db
from app.shell.files import blob_response
from app.shell.templating import templates
from features.exporting import (
    FORMAT_CONTENT_TYPES,
    FORMAT_EXTENSIONS,
    export_bibliography,
    export_with_attachments_zip,
)
from features.pdf_reading import VIEWABLE_CONTENT_TYPES
from features.sharing import MAX_ZIP_BYTES, attachment_in_share, open_share, zip_total_bytes
from features.uploading import download_attachment
from infra.db import bind_account, bind_library

router = APIRouter()

#: 不进导航——收件人不是这个站的用户。
nav = None


@router.get("/s/{token}", response_class=HTMLResponse)
def shared_view(request: Request, token: str, session=Depends(db)):
    view = open_share(session, token)
    if view is None:
        raise HTTPException(status_code=404, detail="这个分享链接不存在或者已经失效")
    response = templates.TemplateResponse(
        request,
        "shared/index.html",
        {"view": view, "token": token},
    )
    # 和模板里的 <meta name="robots"> 双保险：有人直接抓这个响应头也算数。
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@router.get("/s/{token}/a/{attachment_id}")
def shared_attachment(
    request: Request,
    token: str,
    attachment_id: int,
    session=Depends(db),
    store=Depends(blob_store),
):
    """公开链接上的附件。

    授权**全部**在 `features/sharing.attachment_in_share` 里（令牌有效、
    开关开着、这个附件属于这条链接覆盖的某一篇、那一篇还没被软删）。
    这里只负责把字节发出去。
    """
    allowed = attachment_in_share(session, token=token, attachment_id=attachment_id)
    if allowed is None:
        raise HTTPException(status_code=404, detail="这个附件不在这条分享链接里")
    share, attachment = allowed

    # 字节不在服务器上时，用分享者自己的网盘取回来（取完再切回文库库）
    try:
        bind_account(session, share.account_id)
        ensure_local(session, share.account_id, attachment, blob_store=store, secret_key=default_paths().secret_key)
    except AttachmentUnavailable as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    finally:
        bind_library(session, share.library_id)

    _, stream = download_attachment(session, attachment_id, blob_store=store)
    response = blob_response(
        request,
        stream,
        size=attachment.size,
        filename=attachment.filename,
        content_type=attachment.content_type,
        # 只有 PDF 内嵌。别的类型一律当下载发——见模块 docstring。
        inline=attachment.content_type in VIEWABLE_CONTENT_TYPES,
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@router.get("/s/{token}/export")
def shared_export(
    token: str,
    format: str = "ris",
    attachments: bool = False,
    session=Depends(db),
    store=Depends(blob_store),
):
    """把这条链接里的东西导出成参考文献文件，或者连附件打成一个 ZIP。

    **没有新的权限面**：`work_ids` 直接取 `open_share()` 已经算好的那一批
    （所以软删掉的那几篇自动不在里面），两个开关原样跟着走——
    `include_files` 关着就没有 ZIP 这个选项，`include_notes` 关着就不写
    记录自带的备注。重新查一遍"这条链接覆盖哪几篇"是另一份可见性判断，
    必然会和 `open_share` 漂，所以不重新查。
    """
    if format not in FORMAT_EXTENSIONS:
        raise HTTPException(status_code=404, detail=f"不认识的导出格式：{format!r}")
    view = open_share(session, token)
    if view is None or view.is_empty:
        raise HTTPException(status_code=404, detail="这个分享链接不存在或者已经失效")
    work_ids = [item.work.id for item in view.works]

    if attachments:
        if not view.share.include_files:
            raise HTTPException(status_code=404, detail="这条分享链接没有附件")
        total = zip_total_bytes(view)
        if total > MAX_ZIP_BYTES:
            # 413 而不是 404：链接是好的，只是包太大。这里说实话不构成
            # 信息泄露——这些附件收件人本来就能一个一个点开下载。
            raise HTTPException(
                status_code=413,
                detail=f"附件一共 {total // (1024 * 1024)} MB，超过打包上限，"
                f"请在页面上单独下载需要的那几份",
            )
        try:
            bind_account(session, view.share.account_id)
            ensure_works_local(session, view.share.account_id, work_ids, blob_store=store,
                               secret_key=default_paths().secret_key)
        except AttachmentUnavailable as error:
            raise HTTPException(status_code=404, detail=f"打包失败：{error}") from None
        finally:
            bind_library(session, view.share.library_id)
        body = export_with_attachments_zip(
            session,
            library_id=view.share.library_id,
            work_ids=work_ids,
            format=format,
            blob_store=store,
            include_notes=view.share.include_notes,
        )
        return _download(body, "shared-library.zip", "application/zip")

    text = export_bibliography(
        session,
        library_id=view.share.library_id,
        work_ids=work_ids,
        format=format,
        include_notes=view.share.include_notes,
    )
    return _download(
        text.encode("utf-8"),
        f"shared-bibliography.{FORMAT_EXTENSIONS[format]}",
        FORMAT_CONTENT_TYPES[format],
    )


def _download(body: bytes, filename: str, media_type: str) -> Response:
    return Response(
        content=body,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Robots-Tag": "noindex, nofollow",
        },
    )
