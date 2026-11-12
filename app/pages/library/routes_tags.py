"""标签：在文献上打/摘标签，侧栏里调顺序，以及侧栏那一行 `···` 里的
重命名 / 改颜色 / 删除。

★ **分工：行级动作在行上，池级动作在设置页。** 这条线是这样划的——

- **重命名 / 改颜色 / 删除** —— 侧栏那一行的 `···`（这里）**和**设置页。
  都是"对这一个标签"做的事，浏览文献时顺手就想改；设置页同样留着，因为
  **它是唯一列出停用标签的地方**（§48.1），不留就等于一个标签停用之后
  再也改不动、也删不掉了。
- **合并到… / 分组 / 停用·启用** —— 只在设置页。前两个要一个"目标"，
  挂不到任何单独一行上；而停用之后这个标签在侧栏里**压根不渲染**，
  "再启用回来"那个按钮没法长在一个不存在的行上。
- **AI 建议分组 / AI 找重复** —— 只在设置页。它们是对整个标签池做手术，
  Paperpile 的文献库页上也没有。

两处的触发点指向的是**同一批 domain 函数**（`rename_tag`/`set_tag_color`/
`delete_tag`），所以"怎么改一个标签"只有一个住处；各自一条路由只是因为
两边做完要回到的"那一屏"不是同一个东西（跨 page 模块 import 是架构硬约束
禁止的，`_back_to_list` 这类辅助各页一份是设计使然，见 §24.2）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import RedirectResponse

from app.pages.library.guards import _require_library, _require_tag_in_library
from app.pages.library.state import (
    ListState,
    _back_to_list,
    _back_to_list_with_error,
    _back_to_list_with_notice,
    list_state,
)
from app.shell.deps import current_account, db
from domain.accounts import AccountDTO
from domain.tags import (
    TagDisabled,
    TagNameTaken,
    create_tag,
    delete_tag,
    list_tags,
    list_work_ids_for_tag,
    rename_tag,
    reorder_tags,
    set_tag_color,
)
from features.organizing import bulk_remove_tag, create_tag_and_apply

router = APIRouter()


@router.post("/l/{slug_and_id}/works/{work_id}/tags/add")
def add_tag_route(
    slug_and_id: str,
    work_id: int,
    name: str = Form(""),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    if name.strip():
        # 空名字直接忽略、不报错——这页目前没有"操作失败请提示"这套机制，
        # 和删除/恢复按钮一样；真要做统一在后续增量一起加。
        try:
            create_tag_and_apply(
                session, account_id=account.id, library_id=library_id,
                work_ids=[work_id], name=name,
            )
        except TagDisabled as error_detail:
            # 停用的标签打不上（§46.9②）。正常路径上压根走不到这儿——标签▾
            # 下拉里不列停用的，所以选不到它。走到这儿的是**按名字**那条路：
            # 用户在"一个框"里打了一个已停用标签的名字，`create_tag` 的同名
            # 幂等把他接到了那一行上。
            #
            # ★ 这里**必须报出来，而且不能顺手把它启用回来**：关联建了而
            # pill 藏着的话，用户看到的是"点了没反应"；偷偷启用则等于让一个
            # 不起眼的操作改掉一条设置。停用的含义只有一个——"别用它"。
            return _back_to_list_with_error(slug_and_id, state, str(error_detail))
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/tags/create")
def create_bare_tag_route(
    slug_and_id: str,
    name: str = Form(""),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """侧栏"标签"标题旁边那个 ＋——建一个还没打在任何文献上的标签。

    和 `add_tag_route`（在某一篇具体文献上打/顺手新建标签）是两条独立的
    路：这里不需要先选中哪篇文献——`create_tag` 本身就不要求关联任何
    work（见它的 docstring）。之前库里只有"选中文献 → 标签▾ → 新建标签"
    这一条路能建标签，这条是唯一能"先把标签建好，以后再打"的入口。

    同名幂等：已经有同名标签时直接把那一个找出来，不新建第二个
    （`create_tag` 自己的行为）。**如果那个同名标签是停用的，不偷偷启用
    它**——停用的含义只有一个"别用它"，理由同 `add_tag_route` 里那条
    `TagDisabled` 的说明——而是照实告诉用户去哪儿启用。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    try:
        tag = create_tag(session, library_id=library_id, name=name)
    except ValueError as error_detail:
        return _back_to_list_with_error(slug_and_id, state, str(error_detail))
    if not tag.enabled:
        return _back_to_list_with_error(
            slug_and_id, state,
            error=f"「{tag.name}」已经存在，但是停用状态——去设置页的「标签库」启用它",
        )
    session.commit()
    return _back_to_list_with_notice(slug_and_id, state, notice=f"标签「{tag.name}」已经就位")


@router.post("/l/{slug_and_id}/works/{work_id}/tags/{tag_id}/remove")
def remove_tag_route(
    slug_and_id: str,
    work_id: int,
    tag_id: int,
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    bulk_remove_tag(session, account_id=account.id, library_id=library_id, work_ids=[work_id], tag_id=tag_id)
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/tags/{tag_id}/move")
def move_tag_route(
    slug_and_id: str,
    tag_id: int,
    direction: str = Form(...),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """侧栏标签排序——计划里写的是"拖拽排序"，这里换成等价的 ↑/↓ 互换
    相邻位置按钮：省掉拖拽需要的那段 JS（抓 dragstart/dragover/drop 事件、
    算插入位置、再序列化成完整顺序回传），用户能达到的最终效果一样
    （标签池通常几十个量级，逐个移动不是真实的使用障碍），和这个项目
    其余页面"能用简单表单就不上复杂前端"的一贯做法一致。

    `domain.tags.reorder_tags` 要求传入该库**全部**标签 id 的完整顺序
    （不支持只传一个子集），所以这里先用 `list_tags` 取当前全量顺序，
    把 `tag_id` 和它的相邻项互换位置后整份传回去——已经在队首/队尾时
    `direction` 指向队外，直接不做改动，不报错。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)

    if direction not in {"up", "down"}:
        raise HTTPException(status_code=400, detail=f"不认识的方向：{direction!r}")

    # ★ `include_disabled=True` 在这里不是可选的：`reorder_tags` 要求传入
    # 该库**全部**标签 id 的完整顺序，漏掉停用的那几个就等于把它们从
    # `sort_order` 里挤出去——启用回来之后位置全乱了，而且没有任何报错。
    current_order = [
        tag.id
        for tag in list_tags(session, library_id=library_id, include_disabled=True)
    ]
    if tag_id not in current_order:
        raise HTTPException(status_code=404, detail="标签不存在或不属于这个文库")

    index = current_order.index(tag_id)
    neighbor = index - 1 if direction == "up" else index + 1
    if 0 <= neighbor < len(current_order):
        current_order[index], current_order[neighbor] = current_order[neighbor], current_order[index]
        reorder_tags(session, library_id=library_id, tag_ids_in_order=current_order)

    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/tags/{tag_id}/rename")
def rename_tag_route(
    slug_and_id: str,
    tag_id: int,
    name: str = Form(""),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """侧栏 `···` → 重命名。

    两种拒绝都回**一句人话 + 303**，不是 500：名字空着（`ValueError`），
    或者这个库里已经有一个同名标签（`TagNameTaken`——`tags` 上是
    `UNIQUE(library_id, name)`）。后者尤其要说清楚，不然用户只看到"没反应"。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_tag_in_library(session, library_id, tag_id)
    try:
        tag = rename_tag(session, tag_id, name)
    except ValueError:
        return _back_to_list_with_error(slug_and_id, state, error="标签名不能为空")
    except TagNameTaken:
        return _back_to_list_with_error(
            slug_and_id, state,
            error=f"这个库里已经有一个叫「{name.strip()}」的标签了——想合并它们去设置页的「标签库」",
        )
    session.commit()
    return _back_to_list_with_notice(slug_and_id, state, notice=f"标签改名成「{tag.name}」了")


@router.post("/l/{slug_and_id}/tags/{tag_id}/color")
def set_tag_color_route(
    slug_and_id: str,
    tag_id: int,
    color: str = Form(""),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """侧栏 `···` → 改颜色。

    **空串 = 回到按名字 hash 出来的默认色**，不是"没有颜色"（下拉里那一项就叫
    「默认（按名字）」）。认不认识这个色值由显示层兜（`app/shell/tagcolors`），
    `domain/tags` 刻意不校验 CSS。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_tag_in_library(session, library_id, tag_id)
    set_tag_color(session, tag_id, color=color.strip())
    session.commit()
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/tags/{tag_id}/delete")
def delete_tag_route(
    slug_and_id: str,
    tag_id: int,
    confirm: bool = Form(False),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """侧栏 `···` → 删除。**要勾确认框才生效。**

    规矩是 §10.4 那条——**可撤销的不拦，不可撤销的拦**。这一页上别的删除
    （文献进回收站、摘掉一个标签关联）都能回头，而删标签**没有撤销**：它在
    `work_tags` 里的全部关联一起没了，重建一个同名标签是空的。面板里把篇数
    写出来，让用户在按之前就看见代价。

    和设置页那一条是同一道闸、同一句话，因为它们删的是同一个东西。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    tag = _require_tag_in_library(session, library_id, tag_id)
    if not confirm:
        return _back_to_list_with_error(
            slug_and_id, state,
            error="删标签没法撤销——要勾上那个确认框才会真的删",
        )
    used = len(list_work_ids_for_tag(session, tag_id))
    delete_tag(session, tag_id)
    session.commit()
    return _back_to_list_with_notice(
        slug_and_id, state,
        notice=f"标签「{tag.name}」删掉了（从 {used} 篇文献上摘掉了它；文献本身没删）",
    )
