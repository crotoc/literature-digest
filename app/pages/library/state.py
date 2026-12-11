"""`ListState`：用户现在在看的那一屏（视图 + 排序 + 页码 + 全部筛选条件）。

这一屏的十一个字段只有一个用途——操作做完之后把人送回原来那一屏，所以它们是
一个概念、一个类型。路由签名里是一个 `state: ListState = Depends(list_state)`，
重定向是 `_back_to_list(slug, state)`，加减字段只改这个文件。
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

from fastapi import Form, Query
from fastapi.responses import RedirectResponse

from caps.bibformats import ITEM_TYPES
from features.library_browse import DEFAULT_SORT_BY, DEFAULT_SORT_DIR, DEFAULT_VIEW, FACETS, SORT_KEYS, VIEWS


@dataclass(frozen=True)
class ListState:
    """**用户现在在看的那一屏**：视图 + 排序 + 页码 + 全部筛选条件。

    ★ 为什么是一个对象而不是一串参数。原来每个 POST 路由各自收
    `view`/`sort_by`/`sort_dir`/`page` 四个表单字段，筛选条件（标签/文件夹/
    搜索词）压根没收——于是做完任何一次操作都被弹回**未筛选的全库第一页**：
    按「No PDF」筛出 3 篇、删掉一篇，回来是 22 篇。

    补的办法有两种。一种是给 24 个路由各加 5 个字段、50 个重定向调用点各加
    5 个实参——那是把同一件事抄 24 遍，而且留了个"下次加路由忘了带就静默丢
    筛选"的坑。另一种是这个：**这些字段只有一个用途（拼回列表页的 URL），
    所以它们是一个概念，就该是一个类型。** 路由签名里是一个
    `state: ListState = Depends(list_state)`，重定向是 `_back_to_list(slug, state)`，
    字段加减只改这里一处。

    GET 路由（`library_view` / `tag_states_fragment`）不用它：那边是 Query 参数
    而且要把每个字段单独塞进模板上下文，用一个对象反而绕。
    """

    view: str = DEFAULT_VIEW
    sort_by: str = DEFAULT_SORT_BY
    sort_dir: str = DEFAULT_SORT_DIR
    page: int = 1
    tag_ids: tuple[int, ...] = ()
    folder_id: int | None = None
    #: 「只看这一组」——点侧栏上标签分组的那个小标题。它和 `tag_ids` 的区别
    #: 不只是粒度：**组内是 OR**（这一组里任意一个标签标过的都算），而
    #: `tag_ids` 之间是 AND。见 `features/library_browse._compile_filter_work_ids`。
    group_id: int | None = None
    query: str = ""
    facet: str = ""
    item_type: str = ""
    #: 「只看这一篇」——单篇固定链接（卡片 ⋯ 菜单的「复制链接」）那条路。
    #: 它**是一个筛选条件**，不是另一个页面：照真实 Paperpile 核对下来，它的
    #: 单篇链接打开的也是被筛成一篇的库页。所以它跟着这个对象走，操作做完
    #: 之后人还留在那一篇上。
    work_id: int | None = None

    def without_filters(self) -> ListState:
        """同一屏，但把筛选条件清空。

        只给一种情况用：**筛选条件本身不合法**（比如表单里的 `tag_ids` 指向
        别的库的标签）。这时"回到原来那一屏"是做不到的——那一屏渲染不出来，
        GET 路由会 400，用户连失败原因都看不到。所以退回不带筛选的列表，
        把原因显示出来。其余所有失败都应该原样带着筛选条件回去。
        """
        return ListState(view=self.view, sort_by=self.sort_by, sort_dir=self.sort_dir, page=1)

    @property
    def scope(self) -> dict:
        """喂给 `features.library_browse` 的那一组筛选条件。

        三个调用点（导出选区 / 引用选区 / 批量操作）都靠它展开
        「全选所有筛选结果」，**以后加一个筛选维度只改这里**——漏传一个
        的后果是用户看到"全选所有筛选结果（3）"却对全库执行了批量操作
        （`query` 就这么漏过一次，见本文件顶部的注释）。
        """
        return {
            "view": self.view,
            "tag_ids": list(self.tag_ids),
            "folder_id": self.folder_id,
            "group_id": self.group_id,
            "query": self.query or None,
            "facet": self.facet or None,
            "item_type": self.item_type or None,
            "only_work_id": self.work_id,
        }

    @property
    def qs(self) -> str:
        """回列表页的 query string（不带开头的 `?`）。"""
        parts = [
            f"view={self.view}",
            f"sort_by={self.sort_by}",
            f"sort_dir={self.sort_dir}",
            f"page={self.page}",
        ]
        parts += [f"tag_ids={tid}" for tid in self.tag_ids]
        if self.folder_id is not None:
            parts.append(f"folder_id={self.folder_id}")
        if self.group_id is not None:
            parts.append(f"group_id={self.group_id}")
        for name, value in (("query", self.query), ("facet", self.facet), ("item_type", self.item_type)):
            if value:
                parts.append(f"{name}={quote(value)}")
        if self.work_id is not None:
            parts.append(f"work_id={self.work_id}")
        return "&".join(parts)


def _validated_list_state(
    *,
    view: str,
    sort_by: str,
    sort_dir: str,
    page: int,
    tag_ids: list[int],
    folder_id: str,
    group_id: str | int | None,
    query: str,
    facet: str,
    item_type: str,
    work_id: str | int | None,
) -> ListState:
    """校验 + 归一化，`list_state`（表单）和 `list_state_from_query`（查询参数）
    共用这一份。两个读入口是 FastAPI 的要求（表单和查询参数要分别声明），
    **校验只有这一份**。

    **不认识的 `view`/`sort_by`/`sort_dir`/`facet`/`item_type` 退回默认值，不报错。**
    这几个是隐藏字段，值不对说明表单被改过或者是上一版页面留下的——而这时用户刚刚
    成功删了一篇文献，为一个只影响"回哪一屏"的参数给他一个 400 比退回默认视图更糟。
    真正面向用户的那次校验在 GET 路由里（`library_view` 会 400）。
    """
    return ListState(
        view=view if view in VIEWS else DEFAULT_VIEW,
        sort_by=sort_by if sort_by in SORT_KEYS else DEFAULT_SORT_BY,
        sort_dir=sort_dir if sort_dir in ("asc", "desc") else DEFAULT_SORT_DIR,
        page=page if page >= 1 else 1,
        tag_ids=tuple(tag_ids),
        folder_id=int(folder_id) if folder_id.strip().isdigit() else None,
        # 和 `work_id` 同一条：这里只归一化成"正整数或者没有"，**这个组在不在、
        # 是不是这个库的不在这里查**（拿不到 session）。别的库的 id 走到
        # `library_browse` 会撞上那边的库边界检查，不会泄漏别人的东西。
        group_id=_as_positive_int(group_id),
        query=query,
        facet=facet if facet in FACETS else "",
        item_type=item_type if item_type in ITEM_TYPES else "",
        # 只做"是不是一个正整数"这一层归一化。**这一篇在不在这个库里不在这里
        # 查**：那是归属校验，归 `guards._require_work_in_library`，而且这个
        # 函数拿不到 session。不属于这个库的 id 走到 `library_browse` 会筛出
        # 0 篇（`_restrict_to_one_work` 和候选集合取交集），不会泄漏别人的东西。
        work_id=_as_positive_int(work_id),
    )


def _as_positive_int(value: str | int | None) -> int | None:
    if isinstance(value, int):
        return value if value > 0 else None
    if value is None:
        return None
    text = value.strip()
    return int(text) if text.isdigit() and int(text) > 0 else None


def list_state(
    state_view: str = Form(DEFAULT_VIEW),
    state_sort_by: str = Form(DEFAULT_SORT_BY),
    state_sort_dir: str = Form(DEFAULT_SORT_DIR),
    state_page: int = Form(1),
    state_tag_ids: list[int] = Form([]),
    state_folder_id: str = Form(""),
    state_group_id: str = Form(""),
    state_query: str = Form(""),
    state_facet: str = Form(""),
    state_item_type: str = Form(""),
    state_work_id: str = Form(""),
) -> ListState:
    """从表单里读出"用户在看的那一屏"。模板那边由 `hidden_state()` 一次塞全。

    ★ **表单字段名一律带 `state_` 前缀**，而重定向出去的 URL 用的是不带前缀的
    名字（`?view=…&facet=…`，GET 路由那一套）。两边故意不同名，有两个原因：

    1. 这些字段出现在 **17 个表单**里，而每条路由还有自己的字段，裸名字必然
       撞——`/tags/merge` 的 `tag_ids`（要合并哪几个标签）、`/folders/add` 的
       `folder_id`（加到哪个文件夹）、`/works/{id}/edit` 的 `item_type`（这篇
       文献是什么类型）全都和筛选条件同名。撞上之后 FastAPI 会把同一个值喂给
       两边，于是"把这两个标签合并"顺手变成"按这两个标签筛选"。
    2. **连形参名本身都得带前缀**，不能只靠 `alias=`：FastAPI 是按形参名去认
       路径参数的，`/works/{work_id}/folders/{folder_id}/remove` 这条路由上一个
       叫 `folder_id` 的依赖形参会被当成路径参数，直接
       `AssertionError: Cannot use Form for path param`（启动就挂）。

    加了前缀之后 `state_*` 是一块保留命名空间，**以后任何新路由的新字段、新
    路径参数都不可能和它撞**。

    `state_folder_id` / `state_group_id` / `state_work_id` 收 `str` 不是
    `int | None`：隐藏字段在"没筛文件夹"/"没筛分组"/"不是单篇视图"时是空串，
    直接声明成 int 会让每一个表单都 422。

    ⚠️ `state_work_id` 这个前缀尤其不能省：**19 条路由的路径里就有 `{work_id}`**
    （`/works/{work_id}/...`），裸名字会被 FastAPI 当成路径参数，启动即
    `Cannot use Form for path param 'work_id'`。

    校验和归一化在 `_validated_list_state` 里。
    """
    return _validated_list_state(
        view=state_view, sort_by=state_sort_by, sort_dir=state_sort_dir, page=state_page,
        tag_ids=state_tag_ids, folder_id=state_folder_id, group_id=state_group_id,
        query=state_query, facet=state_facet, item_type=state_item_type, work_id=state_work_id,
    )


def list_state_from_query(
    view: str = Query(DEFAULT_VIEW),
    sort_by: str = Query(DEFAULT_SORT_BY),
    sort_dir: str = Query(DEFAULT_SORT_DIR),
    page: int = Query(1),
    tag_ids: list[int] = Query([]),
    folder_id: str = Query(""),
    group_id: str = Query(""),
    query: str = Query(""),
    facet: str = Query(""),
    item_type: str = Query(""),
    work_id: str = Query(""),
) -> ListState:
    """同一个 `ListState`，但从**查询参数**读，用不带前缀的那一套名字。

    给 AJAX 片段用（`tag_states_fragment`）：前端直接把当前页面的 `location.search`
    转给片段，所以名字必须和页面 URL 上的一致，**这一个不能带 `state_` 前缀**。
    片段渲染出来的 mini-form 再用 `hidden_state()` 转成 `state_*` 提交回 POST 路由。

    ⚠️ 代价是它只能挂在路径参数里没有 `view`/`page`/`folder_id`/`group_id`/
    `tag_ids`/`query`/`facet`/`item_type`/`sort_by`/`sort_dir` 的路由上——FastAPI 按形参名
    认路径参数，撞上就是启动即挂（`Cannot use Query for path param`）。现在只有
    `/l/{slug_and_id}/tags/states` 在用，没问题；要挂到别的路由上先看一眼路径。
    """
    return _validated_list_state(
        view=view, sort_by=sort_by, sort_dir=sort_dir, page=page, tag_ids=tag_ids,
        folder_id=folder_id, group_id=group_id, query=query, facet=facet,
        item_type=item_type, work_id=work_id,
    )


def _back_to_list(slug_and_id: str, state: ListState) -> RedirectResponse:
    return RedirectResponse(f"/l/{slug_and_id}/?{state.qs}", status_code=303)


def _back_to_list_with_error(slug_and_id: str, state: ListState, error: str) -> RedirectResponse:
    return RedirectResponse(f"/l/{slug_and_id}/?{state.qs}&error={quote(error)}", status_code=303)


def _back_to_list_with_notice(slug_and_id: str, state: ListState, notice: str) -> RedirectResponse:
    """和上面那个的区别只有颜色：绿色是"在按计划走"（比如已交给扩展去取），
    红色是"这次没成"。都用红的会让"正常但没立刻完成"看起来像出错了。
    """
    return RedirectResponse(f"/l/{slug_and_id}/?{state.qs}&notice={quote(notice)}", status_code=303)
