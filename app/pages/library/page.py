"""列表页本身：库入口重定向、整页渲染、标签三态 AJAX 片段。

写操作都在同目录的 `routes_*.py` 里，各自带一个 router，由 `__init__.py` 合并。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.pages.library.context import SIDEBAR_STEP, _build_library_context, _library_url, sidebar_data, sidebar_view
from app.pages.library.guards import _require_library, _require_work_in_library
from app.pages.library.state import ListState, list_state_from_query
from app.shell.deps import current_account, db
from app.shell.templating import templates
from caps.bibformats import ITEM_TYPES
from domain.accounts import AccountDTO
from domain.libraries import LibraryNotFound, default_library_for_account
from domain.tags import aggregate_states
from features.library_browse import DEFAULT_SORT_BY, DEFAULT_SORT_DIR, DEFAULT_VIEW, FACETS, SORT_KEYS, VIEWS
from infra.db import bind_library

router = APIRouter()


def _to_default_library(account: AccountDTO | None, session):
    """没登录 → 登录页；登录了 → 他的默认库。

    `GET /` 和 `GET /library` **共用这一段**。2026-11-02 之前 `/` 是另一张页面
    （研究意图仪表盘，`app/pages/home/`），用户说"首页不需要"，于是它变成了
    一条重定向——而"重定向到哪"和 `/library` 问的是同一个问题，所以只有一段实现。

    不给 `/` 单开一个 `app/pages/root/` 包：一条重定向撑不起一个页面模块，而
    "目的地拥有这条跳转"是更自然的归属（`default_library_for_account` 本来就在
    这个模块里用）。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        # 「默认库是哪个」只有一个住处（domain/libraries）——`app/api/v1` 也用它，
        # 不然网页落在 A 库、脚本往 B 库灌东西这种不一致没人会发现。
        default = default_library_for_account(session, account.id)
        bind_library(session, default.id)
    except LibraryNotFound:
        # 注册时必然自动建一个同名个人库（features/accounts_auth.register），
        # 走到这里说明数据状态本身坏了，不是用户能自己恢复的场景。
        raise HTTPException(status_code=500, detail="这个账号没有任何文库") from None
    return RedirectResponse(_library_url(default), status_code=303)


@router.get("/", response_class=HTMLResponse)
def root_entry(account: AccountDTO | None = Depends(current_account), session=Depends(db)):
    """`/` 直接去默认库。

    用户 2026-11-02：「去掉首页」。原来这里是研究意图仪表盘，而那上面的东西
    **设置页本来就有**（意图列表、启用/停用、编译、定时都在 `/settings#intents`），
    只有「最近一次运行」和「立即运行」是它独有的 —— 那两样这一轮搬过去了。
    一个只能看不能改、而且内容在别处也有的落地页，是"面多"而不是"功能多"。
    """
    return _to_default_library(account, session)


@router.get("/library", response_class=HTMLResponse)
def library_entry(account: AccountDTO | None = Depends(current_account), session=Depends(db)):
    """和 `/` 一模一样。两条路径都留着：`/library` 是导航栏里那一条（有名字、
    能收藏），`/` 是用户直接敲域名时落到的地方。"""
    return _to_default_library(account, session)


@router.get("/l/{slug_and_id}/", response_class=HTMLResponse)
def library_view(
    slug_and_id: str,
    request: Request,
    view: str = DEFAULT_VIEW,
    sort_by: str = DEFAULT_SORT_BY,
    sort_dir: str = DEFAULT_SORT_DIR,
    page: int = Query(1, ge=1),
    tag_ids: list[int] = Query([]),
    folder_id: int | None = None,
    group_id: int | None = None,
    query: str | None = None,
    facet: str | None = None,
    item_type: str | None = None,
    work_id: int | None = None,
    error: str | None = None,
    notice: str | None = None,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    library_id = _require_library(session, account.id, slug_and_id)

    if view not in VIEWS or sort_by not in SORT_KEYS or sort_dir not in ("asc", "desc"):
        raise HTTPException(status_code=400, detail="筛选/排序参数不对")
    # 空串当"没选"——模板里「清除」那个链接给的就是 `facet=`（比起省掉参数，
    # 空串能让「清除」和别的分面行长得一样，都是一条普通链接）。
    facet = facet or None
    item_type = item_type or None
    if facet is not None and facet not in FACETS:
        raise HTTPException(status_code=400, detail="筛选/排序参数不对")
    if item_type is not None and item_type not in ITEM_TYPES:
        raise HTTPException(status_code=400, detail="筛选/排序参数不对")

    if work_id is not None:
        _require_work_in_library(session, library_id, work_id)

    context = _build_library_context(
        slug_and_id=slug_and_id, library_id=library_id, view=view, sort_by=sort_by, sort_dir=sort_dir,
        page=page, tag_ids=tag_ids, folder_id=folder_id, group_id=group_id, query=query,
        facet=facet, item_type=item_type,
        only_work_id=work_id, error=error, notice=notice, account=account, session=session,
    )
    return templates.TemplateResponse(request, "library/index.html", context)


@router.get("/l/{slug_and_id}/cards", response_class=HTMLResponse)
def cards_fragment(
    slug_and_id: str,
    request: Request,
    state: ListState = Depends(list_state_from_query),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """下拉追加用的片段：**只有** `<li class="work-card">`，没有外层 `<ul>`。

    ★ **和第一页是同一个模板文件**（`library/_cards.html`）。抄两份的后果是只有
    一份会被改，而症状是"往下滚之后卡片少了个按钮"——没人会在改第一页的时候
    想起来还有第二份。

    ★ **「列表状态有哪些」不在这里重新声明**：用的是已有的
    `list_state_from_query`（先例 `/l/{id}/tags/states`），前端把当前页面的
    `location.search` 原样转过来，只把 `page` 换掉。所以加一个筛选维度的时候
    这条路由一个字都不用改——漏传一个维度的后果是"往下滚之后混进了没筛掉的
    文献"，而那是查不出来的。
    参数校验也在那个依赖里（`_validated_list_state`），不在这儿抄第二遍。

    ★ **下一页的哨兵由模板自己带回来**（`_cards.html` 末尾那个
    `{% if page < total_pages %}`）。所以"还有没有下一页"只有一个住处：
    最后一页服务端不出哨兵，于是**结构上**不可能无限请求——不是靠前端数页码
    数对了才停。

    ⚠️ 路径里只有 `slug_and_id`：`list_state_from_query` 的形参名和路径参数撞上
    就是启动即挂（它自己的 docstring 里写了），所以别往这条路径上加
    `page`/`view` 之类的段。
    """
    if account is None:
        raise HTTPException(status_code=401, detail="未登录")
    library_id = _require_library(session, account.id, slug_and_id)
    if state.work_id is not None:
        _require_work_in_library(session, library_id, state.work_id)

    context = _build_library_context(
        slug_and_id=slug_and_id,
        library_id=library_id,
        sort_by=state.sort_by,
        sort_dir=state.sort_dir,
        page=state.page,
        account=account,
        session=session,
        #: 分面计数不在卡片模板里，而追加一页不会改变「整个库里各类有多少」
        #: ——算了是纯白工。实测占一次片段请求的 15%（见 `context.py` 那个参数
        #: 上的注释，连同另一个更值得记住的数字）。
        cards_only=True,
        **state.scope,
    )
    return templates.TemplateResponse(request, "library/_cards.html", context)


@router.get("/l/{slug_and_id}/w/{work_id}", response_class=HTMLResponse)
def single_work_view(
    slug_and_id: str,
    work_id: int,
    request: Request,
    error: str | None = None,
    notice: str | None = None,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """一篇文献的固定链接——卡片 ⋯ 菜单里「复制链接」复制的就是这条。

    **它渲染的就是文献库页本身，只是被筛成了这一篇**，不是另一个模板。这是
    照真实 Paperpile 核对来的形态（2026-10-20，用 DOM dumper + 实际点一次
    Copy link 验的）：它的单篇链接 `…/my-library/<作者-年>-<id>` 打开之后，
    左侧栏原样、顶上多一条可点掉的筛选条、计数变成「1 reference」、搜索框
    变灰——是**被筛成一篇的库页**，没有独立详情页这个东西。

    照这条路走的实际好处：卡片上那一整套交互（标签/附件/笔记/AI 点评/编辑/
    取件状态轮询/⋯ 菜单）**一行都不用重新实现**；另写一个两栏详情页模板就得
    把它们再写一遍，两份必然漂。

    **不做 303 重定向到 `?work_id=` 的形式**：重定向会让地址栏里的链接变样，
    而这条 URL 存在的唯一理由就是"复制给别人/存起来"。它直接渲染，URL 原样留着。

    其它筛选条件这条路由一概不收（没有 `view`/`sort_by`/分面……）——它是个
    固定链接，形状越简单越好；在页面上继续筛选时走的是 `?work_id=` 那条，
    两种形式渲染出来是同一个东西。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)

    context = _build_library_context(
        slug_and_id=slug_and_id, library_id=library_id, view=DEFAULT_VIEW, sort_by=DEFAULT_SORT_BY,
        sort_dir=DEFAULT_SORT_DIR, page=1, tag_ids=[], folder_id=None, only_work_id=work_id,
        error=error, notice=notice, account=account, session=session,
    )
    return templates.TemplateResponse(request, "library/index.html", context)


@router.get("/l/{slug_and_id}/sidebar/lists", response_class=HTMLResponse)
def sidebar_lists_fragment(
    slug_and_id: str,
    request: Request,
    q: str = Query("", max_length=100),
    tags_shown: int = Query(SIDEBAR_STEP, ge=1, le=5000),
    folders_shown: int = Query(SIDEBAR_STEP, ge=1, le=5000),
    state: ListState = Depends(list_state_from_query),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """侧栏的搜索和「再显示 50 个」：只回文件夹、标签两个列表。"""
    if account is None:
        raise HTTPException(status_code=401, detail="未登录")
    library_id = _require_library(session, account.id, slug_and_id)
    side = sidebar_data(session, library_id)
    context = {
        **side, **state.scope, "slug_and_id": slug_and_id, "sort_by": state.sort_by, "sort_dir": state.sort_dir,
        "page": state.page,
        **sidebar_view(side, q=q, tags_shown=tags_shown, folders_shown=folders_shown,
                       tag_ids=state.scope.get("tag_ids"), folder_id=state.scope.get("folder_id")),
    }
    return templates.TemplateResponse(request, "library/_sidebar_lists.html", context)


@router.get("/l/{slug_and_id}/tags/states", response_class=HTMLResponse)
def tag_states_fragment(
    slug_and_id: str,
    request: Request,
    work_ids: list[int] = Query([]),
    state: ListState = Depends(list_state_from_query),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """标签快速分配▾ 展开时 JS fetch 的局部片段：给当前勾选的 work_ids
    算出库里每个标签的三态（all/some/none，`aggregate_states` 早就是为
    这个场景设计的函数，之前没有任何页面调用过它）。选择只存在于浏览
    器 DOM（.work-select 复选框没有随页面一起提交），这是整个文献库页
    唯一需要的一次 AJAX，不是引入新架构。

    整个 `ListState`（视图/排序/页码 + 全部筛选条件）原样透传进片段里每个
    三态按钮的隐藏字段，点击后跳回原来那一屏，不是跳回默认视图——前端把当前
    页面的 `location.search` 一起转过来，所以这里用 `list_state_from_query`。
    """
    if account is None:
        raise HTTPException(status_code=401, detail="未登录")
    library_id = _require_library(session, account.id, slug_and_id)
    states = aggregate_states(session, library_id=library_id, work_ids=work_ids)
    return templates.TemplateResponse(
        request,
        "library/_tag_states.html",
        {
            "states": states,
            "work_ids": work_ids,
            "slug_and_id": slug_and_id,
            # `hidden_state()` 这个宏读的是上下文里这几个名字（和整页渲染时
            # 一样），所以片段这边把 state 摊平，不用在模板里写两套。
            **state.scope,
            "sort_by": state.sort_by,
            "sort_dir": state.sort_dir,
            "page": state.page,
        },
    )
