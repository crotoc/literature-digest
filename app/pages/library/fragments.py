"""局部刷新：批量/单篇操作做完之后只换页面上那两块，不整页刷新。

## 为什么是"服务端渲染片段"，不是"回 JSON 让前端自己改 DOM"

一次批量操作几乎必然同时改动：卡片本身、"共 N 篇"、分面面板里每一行的计数、
侧栏每个标签/文件夹的计数、总页数。走"回 JSON 前端自己改"那条路的话，
**每一种操作都要有自己的一套 DOM 替换逻辑**（11 个 action），而且那些计数
得在 JS 里重算一遍——等于把 `count_facets` 抄一份到前端。两份必然漂。

所以这里只做一件事：**把服务端本来就会渲染的那两块原样渲染一遍**，
客户端按 id 整块换掉。每种操作的 DOM 逻辑是**零**。

## 换哪两块，为什么是这两块

| id | 模板 | 为什么要换 |
|---|---|---|
| `list-region` | `library/_list_region.html` | 排序+计数行、卡片列表、分页——批量操作改的就是这些 |
| `library-sidebar` | `library/_sidebar.html` | 每个标签/文件夹/收藏/回收站的计数 |

**工具栏刻意不换**：它的内容和批量操作结果无关（标签▾ 的三态列表本来就是展开时
另外 fetch 的，文件夹▾ 的列表只有内联新建会改）。不换它，用户正展开着的那个
下拉就不会被顶掉。

提示/错误条也不在片段里：它是一次操作的瞬时反馈，不是列表模型的一部分，
混进去的话每次换列表都要想"上次那条提示还该不该在"。所以它在 JSON 里单独走。

## 没有 JS 的那条路一个字都没改

每条路由仍然默认返回 303 重定向（`_back_to_list*`），只有页面上的 JS 会多带一个
`fragment=true` 表单字段。所以渐进增强，而且现有那一整套"做完操作跳回列表页"的
测试全都还在测真实行为。
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

from app.pages.library.context import _build_library_context
from app.pages.library.state import ListState
from app.shell.templating import templates
from domain.accounts import AccountDTO

#: 被整块换掉的那两个容器。**加一块就在这里加一行**，客户端照着这份清单换，
#: 不在 JS 里另写一份 id 列表。
FRAGMENT_TEMPLATES = {
    "list-region": "library/_list_region.html",
    "library-sidebar": "library/_sidebar.html",
}


def list_fragment_response(
    request: Request,
    *,
    session,
    account: AccountDTO,
    slug_and_id: str,
    library_id: int,
    state: ListState,
    notice: str | None = None,
    error: str | None = None,
) -> JSONResponse:
    """重算整份列表上下文，把那两块各渲染一遍，连提示/错误一起回 JSON。

    `state` 是**要渲染的那一屏**，不一定等于请求里带来的那一屏：筛选条件本身
    不合法时调用方要传 `state.without_filters()`，否则这里渲染会跟着一起炸
    （和 `_back_to_list_with_error` 那条规矩一样，见 `ListState.without_filters`）。

    `error` 在这里**不是 HTTP 错误**：批量操作"3 篇成功 1 篇失败"也走这条，
    列表照样要换成新的。谁该用 4xx 由调用方决定，这一层只负责渲染。
    """
    context = _build_library_context(
        slug_and_id=slug_and_id,
        library_id=library_id,
        sort_by=state.sort_by,
        sort_dir=state.sort_dir,
        page=state.page,
        # 筛选条件统一从 `state.scope` 来——加一个筛选维度只改 ListState 那一处
        **state.scope,
        error=None,
        notice=None,
        account=account,
        session=session,
    )
    # 模板里没有用到 `request`，但 Starlette 的 TemplateResponse 一向会塞进去，
    # 这里跟着塞，免得哪天片段里加了个 url_for 就莫名其妙地崩。
    context["request"] = request

    return JSONResponse(
        {
            "notice": notice,
            "error": error,
            "html": {
                element_id: templates.get_template(name).render(context)
                for element_id, name in FRAGMENT_TEMPLATES.items()
            },
        }
    )
