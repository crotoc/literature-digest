"""app/api/extension/attachments — 右键"附加到当前文献" + 手动打标签/选文件夹。

右键附加（`POST /attachments/attach`）是这次真正新增的能力，其余（打标签、
选文件夹）复用 `domain/tags`、`domain/folders`、`features/organizing` 现成
函数，单篇一条，不走批量 job（批量那条路给的是"一次操作很多篇"的场景，
这里永远只有一篇，job 状态机、失败隔离这些对单篇没有意义）。

**本地校验**（`refs/browser-extension-v3-revival.md` P3 节要求的"校验通过
才上传"）落在 `features/uploading.upload_file` 内部——它调
`caps/fileprobe.check_upload`（magic bytes + 大小上限 + 允许的媒体类型），
和 `fulltext.py` 的 `/upload`、页面手动上传走的是同一道校验，不是第二套。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_api_account
from app.api.extension._guards import current_tags_for_work, require_work_in_account_library
from app.shell.deps import blob_store, db
from domain.attachments import AttachmentDTO
from domain.folders import (
    FolderDTO,
    add_work_to_folder,
    ensure_folder_path,
    list_folder_paths,
    list_folders_for_work,
    remove_work_from_folder,
)
from domain.libraries import default_library_for_account
from domain.tags import TagDTO, add_tag_to_work, list_tags, remove_tag_from_work
from features.organizing import create_tag_and_apply
from features.uploading import upload_file
from infra.db import bind_library

router = APIRouter(tags=["extension-attachments"])


class AttachmentResponse(BaseModel):
    attachment_id: int
    filename: str


@router.post("/attachments/attach")
async def attach(
    work_id: int,
    file: UploadFile = File(...),
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
    store=Depends(blob_store),
) -> AttachmentResponse:
    """右键目标地址抓到的字节，挂到 `work_id`（选中覆盖或当前页面检测判定出的
    那条，由扩展侧决定，这里只管"挂上去"）。`on_conflict="rename"`：扩展没有
    UI 能回答"覆盖还是改名"，自动改名不丢任何一边的文件。"""
    work = require_work_in_account_library(session, auth["account_id"], work_id)
    file_bytes = await file.read()
    attachment: AttachmentDTO = upload_file(
        session,
        library_id=work.library_id,
        work_id=work_id,
        filename=file.filename or "attachment",
        content=file_bytes,
        blob_store=store,
        on_conflict="rename",
    )
    session.commit()
    return AttachmentResponse(attachment_id=attachment.id, filename=attachment.filename)


class TagListResponse(BaseModel):
    tags: list[dict]


@router.get("/tags/list")
async def list_tags_for_picker(
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> TagListResponse:
    """面板里"从已有标签池选"的下拉数据源。"""
    library = default_library_for_account(session, auth["account_id"])
    bind_library(session, library.id)
    tags: list[TagDTO] = list_tags(session, library_id=library.id)
    return TagListResponse(tags=[{"id": t.id, "name": t.name, "color": t.color} for t in tags])


class WorkTagsResponse(BaseModel):
    work_id: int
    tags: list[dict]


@router.get("/tags/for_work")
async def tags_for_work(
    work_id: int,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> WorkTagsResponse:
    """这篇文献现在挂着的标签（带 `ai` 标记），不触发任何 AI 调用——"打标签"
    面板打开时用这个查起始状态，和 `ai.py` 的 `assess`/`tag`/`sections`
    返回的 `tags` 是同一份数据（`current_tags_for_work`），popup 的勾选框
    不用关心这次是从哪条路径打开的。"""
    require_work_in_account_library(session, auth["account_id"], work_id)
    return WorkTagsResponse(work_id=work_id, tags=current_tags_for_work(session, work_id))


class ApplyTagPayload(BaseModel):
    """`tag_id` 和 `name` 二选一：给 `tag_id` 就是"从已有标签池选"，给 `name`
    就是"手动建一个新标签再打上"——和面板上这两个按钮一一对应。"""

    tag_id: int | None = None
    name: str | None = None


@router.post("/tags/create_and_apply")
async def create_and_apply_tag(
    work_id: int,
    payload: ApplyTagPayload,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> dict:
    work = require_work_in_account_library(session, auth["account_id"], work_id)
    if payload.tag_id is not None:
        add_tag_to_work(session, library_id=work.library_id, work_id=work_id, tag_id=payload.tag_id)
        tag_id = payload.tag_id
    elif payload.name:
        tag, _result = create_tag_and_apply(
            session, account_id=auth["account_id"], library_id=work.library_id,
            work_ids=[work_id], name=payload.name,
        )
        tag_id = tag.id
    else:
        raise HTTPException(status_code=400, detail="需要 tag_id 或 name 之一")
    session.commit()
    return {"status": "ok", "tag_id": tag_id}


@router.post("/tags/remove")
async def remove_tag(
    work_id: int,
    tag_id: int,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> dict:
    """卡片上"取消勾选＝不要这一条"的扩展对应物——和页面那个 `×`/勾选框
    提交到同一处底层逻辑（`domain.tags.remove_tag_from_work`），只是入口
    从表单提交换成扩展 API 调用。"""
    require_work_in_account_library(session, auth["account_id"], work_id)
    remove_tag_from_work(session, work_id=work_id, tag_id=tag_id)
    session.commit()
    return {"status": "ok"}


class FolderListResponse(BaseModel):
    folders: list[dict]


@router.get("/folders/list")
async def list_folders_for_picker(
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> FolderListResponse:
    """面板里"选已有文件夹"的下拉数据源，`path` 是给用户看的完整路径。"""
    library = default_library_for_account(session, auth["account_id"])
    bind_library(session, library.id)
    pairs: list[tuple[FolderDTO, str]] = list_folder_paths(session, library_id=library.id)
    return FolderListResponse(folders=[{"id": folder.id, "path": path} for folder, path in pairs])


class AddToFolderPayload(BaseModel):
    """`folder_path` 用 `ensure_folder_path`：路径不存在就按需逐级建好——
    这是"手动选或建文件夹"的"建"那一半，用户不用先去文件夹树里建好再回来选。"""

    folder_path: str


@router.post("/folders/add_work")
async def add_work_to_folder_endpoint(
    work_id: int,
    payload: AddToFolderPayload,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> dict:
    work = require_work_in_account_library(session, auth["account_id"], work_id)
    folder, _created = ensure_folder_path(session, library_id=work.library_id, path=payload.folder_path)
    add_work_to_folder(session, library_id=work.library_id, work_id=work_id, folder_id=folder.id)
    session.commit()
    return {"status": "ok", "folder_id": folder.id}


@router.post("/folders/remove_work")
async def remove_work_from_folder_endpoint(
    work_id: int,
    folder_id: int,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> dict:
    require_work_in_account_library(session, auth["account_id"], work_id)
    remove_work_from_folder(session, work_id=work_id, folder_id=folder_id)
    session.commit()
    return {"status": "ok"}


class WorkFoldersResponse(BaseModel):
    work_id: int
    folders: list[dict]


@router.get("/folders/for_work")
async def folders_for_work(
    work_id: int,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> WorkFoldersResponse:
    """这篇文献现在在哪些文件夹里——popup 的文件夹勾选框打开时用这个查
    起始状态，和 `/tags/for_work` 同一个思路。`path` 和 `/folders/list`
    是同一份数据源（`list_folder_paths`），筛到这篇文献在的那几个。"""
    work = require_work_in_account_library(session, auth["account_id"], work_id)
    applied_ids = {f.id for f in list_folders_for_work(session, work_id)}
    pairs = list_folder_paths(session, library_id=work.library_id)
    return WorkFoldersResponse(
        work_id=work_id,
        folders=[{"id": folder.id, "path": path} for folder, path in pairs if folder.id in applied_ids],
    )


__all__ = ["router"]
