"""domain/feature 的异常 → HTTP 状态码。**这张映射只有这一个住处。**

为什么单独一个文件：`works.py` 和 `exe.py` 都要把同一组异常翻成同一组状态码。
各写一份的代价是具体的——`a//b` 这种写坏的路径在一条路上回 400、在另一条路上
回 404，而两条路本来是同一个功能的两种写法（用户当然会以为是自己哪里写错了）。

翻译只做一件事：挑状态码。信息原文照搬（那些异常的消息是**自教型**的，带着
「那一级实际有哪些」「候选 id 是哪几个」），这一层不改写、不裁剪。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import HTTPException

from domain.folders import (
    AmbiguousFolderPath,
    FolderCycle,
    FolderNotFound,
    InvalidFolderPath,
)
from domain.jobs import JobNotFound
from domain.tags import TagDisabled, TagNotFound


@contextmanager
def as_http() -> Iterator[None]:
    """把这段里抛出来的业务异常翻成 HTTPException。

    `HTTPException` 自己不在拦截名单里，所以调用方自己判出来的 4xx（"两个参数
    只能给一个"那类）照原样往上走，不会被这里改掉。

    `ValueError` 一律 400：仓库里 `ValueError` 的用法是"参数写法不合法"
    （`create_folder` 的空名字、`list_library_page` 不认识的 view），那是请求的
    问题，不是服务器的问题——不翻的话它会变成 500，而 500 的意思是"我坏了"。
    """
    try:
        yield
    except InvalidFolderPath as exc:
        # 400 而不是 404：路径写坏了是**请求**的问题。回「找不到」会把人打发去翻
        # 文件夹列表，而那条路径根本不是一条路径。
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except AmbiguousFolderPath as exc:
        # 409：指不到唯一一个。**绝不挑一个**，把候选 id 列出来让调用方选。
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except FolderCycle as exc:
        # 400：「把一个文件夹挪进它自己的子孙」是请求本身不合法，不是冲突。
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except TagDisabled as exc:
        # 409：标签**当前的状态**和这个请求冲突。停用的含义只有一个——别用它
        # ——所以这里既不偷偷启用它，也不静悄悄跳过（§46.9②）。
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except (FolderNotFound, JobNotFound, TagNotFound) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
