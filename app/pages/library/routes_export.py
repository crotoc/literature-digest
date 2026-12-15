"""导出与引用：整库导出、导出选区、批量复制 citation key / LaTeX cite。

后两条和批量操作共用 `selection_mode` 机制（`explicit` / `all_filtered`），
两种模式都要经过 `resolve_selection`，不能让 explicit 直接用提交来的 work_ids。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response

from app.pages.library.guards import _require_library, _require_work_in_library
from app.pages.library.state import ListState, _back_to_list_with_error, list_state
from app.shell import library_export, storage_targets
from app.shell.attachment_fetch import AttachmentUnavailable, ensure_works_local
from app.shell.backups import default_paths
from app.shell.deps import blob_store, current_account, db
from app.worker.library_export_job import active_tokens, enqueue_export
from caps.bibformats import SUPPORTED_FORMATS
from domain.accounts import AccountDTO
from domain.folders import FolderNotFound
from domain.tags import TagNotFound
from domain.works import list_work_ids
from features.exporting import (
    FORMAT_CONTENT_TYPES,
    FORMAT_EXTENSIONS,
    cite_formatted_many,
    cite_keys,
    cite_latex,
    cite_record_text,
    export_bibliography,
    export_with_attachments_zip,
    resolve_citation_style,
)
from features.library_browse import resolve_selection

router = APIRouter()


def export_dialog_context(session, account_id: int) -> dict:
    """「只带附件位置」那一栏要告诉用户：网盘里是哪个文件夹。"""
    target = storage_targets.attachment_target(session, account_id)
    return {"export_drive_folder": target.attachment_folder if target else "ScholarMind/files"}


#: 格式表搬到了 `features/exporting`（那边也有一份一模一样的，而"RIS 文件的
#: 后缀是 .ris"是一个事实不是两个）。这两个名字留着是因为本文件里用了十几处。
_EXPORT_CONTENT_TYPES = FORMAT_CONTENT_TYPES
_EXPORT_EXTENSIONS = FORMAT_EXTENSIONS


@router.get("/l/{slug_and_id}/export")
def export_library_route(
    slug_and_id: str,
    format: str = "ris",
    with_attachments: bool = False,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    store=Depends(blob_store),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)

    if format not in SUPPORTED_FORMATS:
        raise HTTPException(status_code=400, detail=f"不支持的导出格式：{format!r}")

    # 只导出未删除的条目——回收站里的东西用户已经表示不要了，导出当作
    # "还在库里的内容快照"，跟 library_browse 的 all 视图默认排除已删
    # 是同一个方向。不分页、不走选择集：v1 范围就是"整库"，批量/选中项
    # 导出留给选择集机制落地之后。
    work_ids = list_work_ids(session, library_id=library_id)

    if with_attachments:
        # 计划「③ 导出」里的"RIS + PDF ZIP"——附件原文件和参考文献文件
        # 平级打进一个 ZIP，不是"Zotero RIS 含附件相对路径关联"（那个
        # 需要 Record 多一个专用字段约定，见 features/exporting 的
        # README 刻意裁剪范围）。
        try:
            ensure_works_local(session, account.id, work_ids, blob_store=store, secret_key=default_paths().secret_key)
        except AttachmentUnavailable as error:
            raise HTTPException(status_code=404, detail=f"导出失败：{error}") from None
        zip_body = export_with_attachments_zip(
            session, library_id=library_id, work_ids=work_ids, format=format, blob_store=store,
            include_tags=True,
        )
        return Response(
            content=zip_body,
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="library.zip"'},
        )

    body = export_bibliography(
        session, library_id=library_id, work_ids=work_ids, format=format, include_tags=True)

    ext = _EXPORT_EXTENSIONS[format]
    return Response(
        content=body,
        media_type=_EXPORT_CONTENT_TYPES[format],
        headers={"Content-Disposition": f'attachment; filename="library.{ext}"'},
    )


@router.post("/l/{slug_and_id}/export-selection")
def export_selection_route(
    slug_and_id: str,
    format: str = Form("ris"),
    with_attachments: bool = Form(False),
    work_ids: list[int] = Form([]),
    selection_mode: str = Form("explicit"),
    # 「全选所有筛选结果（N）」里那个 N 是页面上显示的 total，而 total 受
    # `state` 里每一个筛选条件影响；把整个 state 传进 `resolve_selection`，
    # 否则用户看到"全选所有筛选结果（3）"却对全库执行了批量操作。
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    store=Depends(blob_store),
):
    """导出"当前选区"，和 `/export`（整库导出）是两条独立路由，不是同一条
    路由加分支——整库导出的"不分页、不走选择集"是它自己 docstring 里
    明确的 v1 裁剪，这条新路由不改它的行为，只是补上当时留白的那部分。

    选区复用批量操作路由（`batch_action_route`）同一套 `selection_mode`
    机制：`"explicit"`（默认）直接用页面上勾中的 `work_ids`；
    `"all_filtered"` 当场用 `resolve_selection` 把 `tag_ids`/`folder_id`/
    `view` 筛选条件展开成 id 列表。explicit 模式下混进别的库的 work_id
    不需要单独挡——`domain.works.list_works`（`export_bibliography`/
    `export_with_attachments_zip` 内部都走它）本身就是按 `library_id`
    过滤的查询构造器，不属于这个库的 id 会被静默滤掉，不是信任客户端
    传来的 id 没被篡改。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)

    if format not in SUPPORTED_FORMATS:
        raise HTTPException(status_code=400, detail=f"不支持的导出格式：{format!r}")

    if selection_mode == "all_filtered":
        try:
            work_ids = resolve_selection(
                session, library_id=library_id, mode="all_filtered",
                **state.scope,
            )
        except (ValueError, TagNotFound, FolderNotFound) as error_detail:
            # 报错的是筛选条件自己，带着它回去只会让列表页也 400
            return _back_to_list_with_error(
                slug_and_id, state.without_filters(), error=str(error_detail)
            )
    elif selection_mode != "explicit":
        raise HTTPException(status_code=400, detail=f"不认识的 selection_mode：{selection_mode!r}")

    if not work_ids:
        return _back_to_list_with_error(
            slug_and_id, state, error="没有选中任何文献"
        )

    if with_attachments:
        try:
            ensure_works_local(session, account.id, work_ids, blob_store=store, secret_key=default_paths().secret_key)
        except AttachmentUnavailable as error:
            raise HTTPException(status_code=404, detail=f"导出失败：{error}") from None
        zip_body = export_with_attachments_zip(
            session, library_id=library_id, work_ids=work_ids, format=format, blob_store=store,
            include_tags=True,
        )
        return Response(
            content=zip_body,
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="selection.zip"'},
        )

    body = export_bibliography(
        session, library_id=library_id, work_ids=work_ids, format=format, include_tags=True)
    ext = _EXPORT_EXTENSIONS[format]
    return Response(
        content=body,
        media_type=_EXPORT_CONTENT_TYPES[format],
        headers={"Content-Disposition": f'attachment; filename="selection.{ext}"'},
    )


# ── 导出到 Zotero：后台生成，好了下载 ────────────────────────────────────────

def _zotero_export(token: str, slug_and_id: str, account, session) -> library_export.Draft:
    if account is None:
        raise HTTPException(status_code=401, detail="登录已失效，请刷新页面重新登录")
    library_id = _require_library(session, account.id, slug_and_id)
    try:
        export = library_export.get(account.id, token)
    except library_export.LibraryExportError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    if export.meta["library_id"] != library_id:
        raise HTTPException(status_code=404, detail="这份导出不属于这个文库")
    return export


@router.post("/l/{slug_and_id}/zotero-exports")
def start_zotero_export(
    slug_and_id: str,
    scope: str = Form("library"),
    mode: str = Form(library_export.ZIP),
    root: str = Form(""),
    work_ids: list[int] = Form([]),
    selection_mode: str = Form("explicit"),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        raise HTTPException(status_code=401, detail="登录已失效，请刷新页面重新登录")
    library_id = _require_library(session, account.id, slug_and_id)
    if scope == "library":
        chosen = list_work_ids(session, library_id=library_id)
    elif selection_mode == "all_filtered":
        try:
            chosen = resolve_selection(session, library_id=library_id, mode="all_filtered", **state.scope)
        except (ValueError, TagNotFound, FolderNotFound) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    else:
        # 混进来的别的库的 id 由 `list_works` 按 library_id 滤掉
        chosen = work_ids
    try:
        export = library_export.create(account.id, library_id, work_ids=list(chosen), mode=mode, root=root)
    except library_export.LibraryExportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    enqueue_export(session, account.id, export)
    return library_export.status(export, active=True)


@router.get("/l/{slug_and_id}/zotero-exports")
def list_zotero_exports(
    slug_and_id: str, account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    """最近的导出。打开弹框就会问一次，所以顺手记成「看过了」。"""
    if account is None:
        raise HTTPException(status_code=401, detail="登录已失效，请刷新页面重新登录")
    library_id = _require_library(session, account.id, slug_and_id)
    active = active_tokens(session, account.id)
    out = []
    for export in library_export.recent(account.id):
        if export.meta["library_id"] != library_id:
            continue
        status = library_export.status(export, active=export.token in active)
        if status["state"] != library_export.QUEUED:
            (export.path / "seen").touch()
        out.append(status)
    return out


@router.get("/l/{slug_and_id}/zotero-exports/{token}/download")
def download_zotero_export(
    slug_and_id: str, token: str, account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    export = _zotero_export(token, slug_and_id, account, session)
    try:
        path, filename = library_export.result_file(export)
    except library_export.LibraryExportError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    return FileResponse(path, media_type="application/octet-stream", filename=filename)


@router.get("/l/{slug_and_id}/works/{work_id}/cite")
def cite_work_route(
    slug_and_id: str,
    work_id: int,
    format: str = "ris",
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)

    if format not in SUPPORTED_FORMATS:
        raise HTTPException(status_code=400, detail=f"不支持的导出格式：{format!r}")

    body = cite_record_text(session, work_id=work_id, format=format)

    ext = _EXPORT_EXTENSIONS[format]
    return Response(
        content=body,
        media_type=_EXPORT_CONTENT_TYPES[format],
        headers={"Content-Disposition": f'attachment; filename="work-{work_id}.{ext}"'},
    )


@router.post("/l/{slug_and_id}/cite-selection")
def cite_selection_route(
    slug_and_id: str,
    cite_format: str = Form("keys"),
    latex_command: str = Form("cite"),
    work_ids: list[int] = Form([]),
    selection_mode: str = Form("explicit"),
    # 「全选所有筛选结果（N）」里那个 N 是页面上显示的 total，而 total 受
    # `state` 里每一个筛选条件影响；把整个 state 传进 `resolve_selection`，
    # 否则用户看到"全选所有筛选结果（3）"却对全库执行了批量操作。
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """批量引用复制——三种格式：格式化引用 / citation key / LaTeX `\\cite{}`。
    计划「② 引用」里点名这是多选批量场景（`cite_keys`/`cite_latex`/
    `cite_formatted_many` 天生接收一组 work_ids），和这页其余单篇操作
    （`cite_work_route` 一次只认一个 work_id）不是同一回事，现在"全选所有
    筛选结果"落地了，轮到它。

    `citation` 那一支是 2026-10-23 加的，它是全站**唯一**读「引用样式」那个
    设置的地方——在它之前那个设置什么都不做（见下面那个分支里的注释）。

    和 `export_selection_route`/`batch_action_route` 不一样的地方：这里
    **两种** `selection_mode` 都要经过 `resolve_selection`，不能让
    explicit 模式把 `work_ids` 原样传给 `features.exporting.cite_keys`/
    `cite_latex`/`cite_formatted_many`——那几个函数内部只是逐个
    `get_work(db, work_id)`，不核对 work_id 是否属于传入的库（和 annotating/uploading 那几个已经在别处
    修过的"裸 work_id 没有 ownership 检查"是同一类问题），而
    `export_bibliography`/`export_with_attachments_zip` 走的
    `domain.works.list_works` 本身是按 `library_id` 过滤的查询构造器，
    不需要这道额外过滤——两条路由的处理不一样是因为底下接的函数本身
    安全模型不一样，不是疏忽。`resolve_selection(mode="explicit", ...)`
    内部调 `list_work_ids` 按库过滤，不属于的 id 静默丢弃。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)

    if cite_format not in {"keys", "latex", "citation"}:
        raise HTTPException(status_code=400, detail=f"不认识的引用格式：{cite_format!r}")
    if selection_mode not in {"explicit", "all_filtered"}:
        raise HTTPException(status_code=400, detail=f"不认识的 selection_mode：{selection_mode!r}")

    try:
        resolved_ids = resolve_selection(
            session, library_id=library_id, mode=selection_mode, work_ids=work_ids,
            **state.scope,
        )
    except (ValueError, TagNotFound, FolderNotFound) as error_detail:
        # 报错的是筛选条件自己，带着它回去只会让列表页也 400
        return _back_to_list_with_error(
            slug_and_id, state.without_filters(), error=str(error_detail)
        )

    if not resolved_ids:
        return _back_to_list_with_error(
            slug_and_id, state, error="没有选中任何文献"
        )

    if cite_format == "latex":
        body = cite_latex(session, work_ids=resolved_ids, command=latex_command)
    elif cite_format == "citation":
        # ★ 样式**从账号的设置来**，不从表单来：设置页那张「引用样式」卡片是
        #   这个值唯一的住处（`resolve_citation_style` 自带 账号 → 站点 → 代码
        #   默认值 三级回退）。让页面传上来就等于同一个答案有两个住处，而其中
        #   一个是用户改不到的。
        #
        #   2026-10-23 之前这个设置**什么都不做**：读它的只有
        #   `features/exporting.cite_formatted`，而那个函数全仓零调用方
        #   （只被自己的测试调）——又一处"后端在、UI 入口缺"的面。这一行就是
        #   给它接上的那个消费方。
        style = resolve_citation_style(session, account_id=account.id)
        formatted = cite_formatted_many(session, work_ids=resolved_ids, style=style)
        # 顺序跟着 `resolved_ids`（= 用户看到的那个顺序），和下面 keys 那条一致
        body = "\n".join(formatted[work_id] for work_id in resolved_ids if work_id in formatted)
    else:
        keys = cite_keys(session, work_ids=resolved_ids)
        body = "\n".join(keys[work_id] for work_id in resolved_ids if work_id in keys)
    return PlainTextResponse(body)
