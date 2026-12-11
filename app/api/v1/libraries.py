"""`resolve_library` —— 「`library` 这一段指哪个库」唯一的住处。

原来这个文件还挂着 `GET /api/v1/libraries` 和 `GET .../folders` 两条路由；
2026-10-28 它们并进了 `exe?cmd=libs` / `cmd=dirs`——「我有哪些库」「有哪些文件夹」
这两个问题各只该有一个出口，而统一成 `exe` 正是用户要的形状。所以这个模块
**不再有 router**，`discover_apis()` 本来也只扫子包的 `router`。
"""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.orm import Session

from domain.libraries import (
    LibraryDTO,
    LibraryNotFound,
    default_library_for_account,
    list_libraries_for_account,
)
from infra.db import bind_library


def resolve_library(session: Session, account_id: int, library: str | None) -> LibraryDTO:
    """解析出文库并把这个请求的文库表指到它上面（见 `_find_library` 的解析顺序）。"""
    found = _find_library(session, account_id, library)
    bind_library(session, found.id)
    return found


def _find_library(session: Session, account_id: int, library: str | None) -> LibraryDTO:
    """把 URL 里那一段解析成一个确定的文库。顺序是定死的，不是试探：

    0. **没给**（`POST /api/v1/works` 这种不带库段的写法）→ 账号的**默认库**，
       也就是 `domain.libraries.default_library_for_account`——和网页上
       `/library` 落在哪个库**用的是同一个判断**（用户 2026-10-28：「应该就用
       默认的用户的library / 或者第一个library」）。
    1. **全是数字** → 当 id（`/libraries/33/works` 照样能用）
    2. 否则 → 在"我是成员的那些库"里按**名字精确匹配**

    `libraries.name` 上**没有唯一约束**，所以名字这一档和文件夹路径同一套三档：
    恰好 1 个就用它；0 个或 ≥2 个都报错，并且**把我的库列在错误信息里**——
    一个只说"找不到"的报错会让人回去翻网页，而那正是要治的病。

    刻意**不**认 `/l/` 那种 slug（`selfcheck-e7-的文库-33`）：多一种写法就多一个
    "两种写法指向不同库时听谁的"的问题，而 `exe?cmd=libs` 已经让你不用
    从地址栏抄了。
    """
    if library is None:
        try:
            return default_library_for_account(session, account_id)
        except LibraryNotFound:
            raise HTTPException(status_code=404, detail="这个账号没有任何文库") from None

    mine = list_libraries_for_account(session, account_id)
    if library.isdigit():
        wanted = int(library)
        for row in mine:
            if row.id == wanted:
                return row
        raise HTTPException(
            status_code=404,
            detail=f"文库 {wanted} 不存在或你不是它的成员。你的文库："
            + _describe(mine),
        )

    matches = [row for row in mine if row.name == library]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise HTTPException(
            status_code=404,
            detail=f"没有叫 {library!r} 的文库。你的文库：" + _describe(mine),
        )
    ids = "、".join(str(row.id) for row in matches)
    raise HTTPException(
        status_code=409,
        detail=f"有 {len(matches)} 个文库都叫 {library!r}（id: {ids}），"
        f"这个名字指不到唯一一个——改用 id",
    )


def _describe(libraries: list[LibraryDTO]) -> str:
    if not libraries:
        return "（一个都没有）"
    return "、".join(f"{row.id}={row.name!r}" for row in libraries)
