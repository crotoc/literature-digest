"""人名怎么写出来，以及「作者; 作者 · 年 · 期刊」那一行。

放 `app/shell` 的理由和 `app/shell/tagcolors`、`app/shell/liburl` 一字不差：
**几个地方都要用它**，而跨 page import 是架构硬约束禁止的。

这一条规则原来只住在 Jinja 里（`library/_macros.html` 的 `author_name` 宏，以及
去重那张页面里抄的一份）。2026-10-30 待处理栈需要在**服务端**拼好这一行交给 JSON
（popup 是 JS 渲染的，拿不到 Jinja 宏），于是它成了第三个调用方。

★ 为了不变成"Jinja 一份、Python 一份"，`display_name` 在
`app/main.py` 里注册成 Jinja 过滤器 `author_name`，那个宏改成调它。
**规则只有这一个住处。**

不放 `caps/`：caps 不认识 `Person`。不放 `domain/works`：那一层只负责把用户给的
`family`/`given`/`literal` 原样存下来，怎么**显示**不是它的事。
"""

from __future__ import annotations

from collections.abc import Sequence


def display_name(author) -> str:
    """一个作者写成一行。

    `literal` 优先——那是"这个名字没法拆成姓/名"的情况（机构作者、
    "et al."、非西方姓名顺序），导入时原样存下来的，不要去拆它。
    """
    literal = getattr(author, "literal", "") or ""
    if literal:
        return literal
    family = getattr(author, "family", "") or ""
    given = getattr(author, "given", "") or ""
    return f"{family} {given}".strip() if given else family


#: 一行里最多列几个作者。超了就省略——这一行是给人**扫一眼判断是不是同一篇**用的，
#: 不是完整著录。卡片上那条（`_list_region.html`）用的是另一个口径（前 5 + 后 5），
#: 因为那里是正文、有横向空间；popup 的类别条目窄得多。
_MAX_AUTHORS_IN_BYLINE = 3


def byline(authors: Sequence, *, year=None, journal: str = "") -> str:
    """「作者; 作者 · 年 · 期刊」。缺的那一段**整段省掉**，不留空的分隔符。"""
    names = [display_name(author) for author in authors or ()]
    names = [name for name in names if name]
    if len(names) > _MAX_AUTHORS_IN_BYLINE:
        names = [*names[:_MAX_AUTHORS_IN_BYLINE], "等"]
    parts = ["; ".join(names)] if names else []
    if year:
        parts.append(str(year))
    if journal:
        parts.append(journal)
    return " · ".join(parts)
