"""文件夹：新建/改名/移动/删除，以及单篇加入/移出。

加入/移出走 `features.organizing` 的单项批量函数（work_ids=[单个 id]），它们
内部已经校验过 work 归属，所以这两条不另调 `_require_work_in_library`。

★ 2026-10-26：文件夹树的管理动作（建/改名/移动/删除）本来住在一个独立的
`app/pages/folders` 页上，而且正准备搬进设置页。核对真实 Paperpile 之后推翻了
——它**压根没有"管理文件夹的地方"**：鼠标移到左侧栏某个文件夹上会浮出一个
`···`，菜单里就是 Rename / Create subfolder… / Share… / Export… / Download
files as ZIP… / Delete。所以那个页整个删掉，四条路由搬到这里，提交完回到用户
正看着的那一屏（`ListState`），而不是把人弹去另一个页面。

由此也消掉了"新建文件夹"的两个住处：原来根级新建走这里的
`folders/quick-create`、带父节点的新建走那个页的 `folders/create`。现在只有
`folders/create` 一条，`parent_folder_id` 留空就是根级。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import RedirectResponse

from app.pages.library.guards import (
    _require_folder_in_library,
    _require_library,
    _require_work_in_library,
)
from app.pages.library.state import (
    ListState,
    _back_to_list,
    _back_to_list_with_error,
    _back_to_list_with_notice,
    list_state,
)
from app.shell.deps import current_account, db
from domain.accounts import AccountDTO
from domain.folders import (
    FolderCycle,
    create_folder,
    delete_folder,
    move_folder,
    rename_folder,
)
from features.organizing import bulk_add_to_folder, bulk_remove_from_folder

router = APIRouter()


# ★ 固定路径段（/create）必须声明在同位置的路径参数（/{folder_id}/…）之前，
# 否则 FastAPI 会先拿 "create" 去配 folder_id 然后 422（§46.10 J15）。
@router.post("/l/{slug_and_id}/folders/create")
def create_folder_route(
    slug_and_id: str,
    name: str = Form(""),
    parent_folder_id: str = Form(""),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """新建一个文件夹。`parent_folder_id` 留空 = 建在根上（工具栏「文件夹▾」
    里的内联新建走这条路），带上 = 建成那个文件夹的子文件夹（侧栏 `···` 的
    「新建子文件夹…」走这条）。两个入口共用一条路由，因为它们做的是同一件事。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)

    parent_id: int | None = None
    if parent_folder_id.strip():
        if not parent_folder_id.strip().isdigit():
            raise HTTPException(status_code=400, detail="parent_folder_id 不是合法的 id")
        parent_id = int(parent_folder_id.strip())
        _require_folder_in_library(session, library_id, parent_id)

    try:
        create_folder(session, library_id=library_id, name=name, parent_folder_id=parent_id)
    except ValueError as error_detail:
        return _back_to_list_with_error(slug_and_id, state, error=str(error_detail))
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/folders/{folder_id}/rename")
def rename_folder_route(
    slug_and_id: str,
    folder_id: int,
    name: str = Form(""),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_folder_in_library(session, library_id, folder_id)

    if not name.strip():
        return _back_to_list_with_error(slug_and_id, state, error="文件夹名不能为空")

    rename_folder(session, folder_id, name)
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/folders/{folder_id}/move")
def move_folder_route(
    slug_and_id: str,
    folder_id: int,
    new_parent_folder_id: str = Form(""),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """把一个文件夹挪到别的父节点下，留空 = 挪到根。

    候选列表是页面给的，所以"挪进自己的子孙"这种会造出环的请求照样可能发上来
    （过期的那一屏、或者手写的表单）。`domain.folders.move_folder` 自己会抛
    `FolderCycle`，这里把它翻成一条横幅——**不是 500**。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_folder_in_library(session, library_id, folder_id)

    new_parent_id: int | None = None
    if new_parent_folder_id.strip():
        if not new_parent_folder_id.strip().isdigit():
            raise HTTPException(status_code=400, detail="new_parent_folder_id 不是合法的 id")
        new_parent_id = int(new_parent_folder_id.strip())
        _require_folder_in_library(session, library_id, new_parent_id)

    try:
        move_folder(session, folder_id, new_parent_id)
    except FolderCycle as error:
        return _back_to_list_with_error(slug_and_id, state, error=error.message)
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/folders/{folder_id}/delete")
def delete_folder_route(
    slug_and_id: str,
    folder_id: int,
    confirm: bool = Form(False),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """★ 这一页上少数几个**要勾确认**的删除之一（§10.4 可撤销的不拦、不可撤销
    的拦）。`delete_folder` 会**连整棵子树一起删**，并摘掉所有 work↔folder 的
    归属——文献本身一篇都不删，但那些归属没有任何办法一键恢复，和「删标签」
    「删分组」是同一档。删到回收站那种能 Restore 的才不拦。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    folder = _require_folder_in_library(session, library_id, folder_id)

    if not confirm:
        return _back_to_list_with_error(
            slug_and_id,
            state,
            error="删除文件夹会连它下面的子文件夹一起删掉，没法撤销——要勾上那个确认框才会真的删",
        )

    delete_folder(session, folder_id)
    return _back_to_list_with_notice(
        slug_and_id, state, notice=f"已删掉文件夹「{folder.name}」（连同它下面的子文件夹；文献本身没删）"
    )


@router.post("/l/{slug_and_id}/works/{work_id}/folders/add")
def add_folder_route(
    slug_and_id: str,
    work_id: int,
    folder_id: str = Form(""),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    # bulk_add_to_folder 内部的 _check_work_scope 校验不通过时抛的是裸
    # ValueError（会变成未处理的 500），不是像 _require_work_in_library
    # 这样的 HTTPException(404)——这里先自己查一遍，把跨库 work_id 这个
    # 攻击面挡在页面层，和笔记/元数据路由统一成同一种失败方式。
    _require_work_in_library(session, library_id, work_id)
    folder_id_text = folder_id.strip()
    if folder_id_text:
        # 没选文件夹（下拉空值）直接忽略、不报错——和空标签名同一个尺度。
        if not folder_id_text.isdigit():
            raise HTTPException(status_code=400, detail="folder_id 不是合法的 id")
        # folder_id 不属于这个库会从 bulk_add_to_folder 内部直接抛
        # ValueError，和 tag_id 越界时的既有行为一致，不在这里额外兜底。
        bulk_add_to_folder(
            session,
            account_id=account.id,
            library_id=library_id,
            work_ids=[work_id],
            folder_id=int(folder_id_text),
        )
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/works/{work_id}/folders/{folder_id}/remove")
def remove_folder_route(
    slug_and_id: str,
    work_id: int,
    folder_id: int,
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)
    bulk_remove_from_folder(
        session, account_id=account.id, library_id=library_id, work_ids=[work_id], folder_id=folder_id
    )
    return _back_to_list(slug_and_id, state)
