"""一个库的 URL 前缀：`/l/<name-slug>-<id>/`。

放 `app/shell` 而不是某一个页面里，理由和 `app/shell/tagcolors` 一字不差：
**几个页面都要用它**，而跨 page 模块 import 是架构硬约束禁止的。2026-10-30 之前
它在 `app/pages/library/context.py` 和 `app/pages/dedupe/page.py` 里**各有一份**，
而待处理栈（`app/pages/activity/attention.py`）要给「去解决」拼一条能点的链接，
再抄第三份就该挨揍了。

不放 `caps/`：caps 不认识任何上层概念，而这里要认识 `LibraryDTO`。
不放 `domain/libraries`：那一层不该知道 HTTP 路径长什么样。

★ **slug 那一截是给人看的，解析时被忽略。** `app/pages/library/guards.py` 的
`_parse_library_id` 只取最后一个 `-` 之后的数字。所以库改名之后旧链接照样能用
（Paperpile 的分享链接也是这个性质）。知道这一点很重要：**别**因为"反正会被忽略"
就自己拼一个 `/l/-33/`——那样库名就从 URL 里消失了，用户复制链接给自己看的时候
分不出是哪个库。
"""

from __future__ import annotations

from fastapi import HTTPException

from caps.slug import slugify
from domain.libraries import LibraryDTO, LibraryNotFound, resolve_scope
from infra.db import bind_library


def library_path(library: LibraryDTO) -> str:
    """这个库的页面路径，**带末尾斜杠**（和路由上登记的形状一致）。"""
    return f"/l/{slugify(library.name, separator='-')}-{library.id}/"


def library_id_from_segment(slug_and_id: str) -> int:
    """`library_path` 的反向：从 URL 里那一截取出 `library_id`。

    ★ **只认最后一个 `-` 之后的数字**，前面那一截（slug）整个忽略。所以库改名之后
      旧链接照样能用。认不出来就 404，而不是 500——那是个用户敲错的地址，不是 bug。
    """
    _, _, tail = slug_and_id.rpartition("-")
    if not tail.isdigit():
        raise HTTPException(status_code=404, detail="不是合法的文库地址")
    return int(tail)


def require_library(session, account_id: int, slug_and_id: str) -> int:
    """「这是不是他的库」—— 解析 + 成员校验，回 `library_id`。

    几个页面都要它，所以住在这儿（2026-10-30 之前 `app/pages/library/guards.py` 和
    `app/pages/dedupe/page.py` 各有一份）。库不存在和不是成员**报同一个 404**：
    分开报等于让人靠报错枚举出别人有多少个库（`resolve_scope` 的 docstring 里那条
    理由，这里只是别把它在 HTTP 层又拆开）。
    """
    library_id = library_id_from_segment(slug_and_id)
    try:
        resolve_scope(session, account_id=account_id, library_id=library_id)
    except LibraryNotFound:
        raise HTTPException(status_code=404, detail="文库不存在或你不是它的成员") from None
    bind_library(session, library_id)          # 确认是他的库之后，文库表才指到这个库上
    return library_id
