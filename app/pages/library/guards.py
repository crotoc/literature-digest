"""做事之前的两类前置检查：**这东西归不归你**、**你配好了没有**。

归属校验（`_require_*`）存在的理由：好几个 feature 的函数只认 id、不核对那个
id 是不是真的属于传进去的库（`remove_attachment`/`download_attachment` 连
work_id 都不查）。页面层在这里补齐，并且**一律 404 而不是 403**——不区分
"没有这条"和"有但不是你的"，否则 404/403 的差别本身就是一个可枚举的信息泄露。
"""

from __future__ import annotations

from fastapi import HTTPException

from app.shell.liburl import library_id_from_segment, require_library
from domain.attachments import AttachmentDTO, AttachmentNotFound, get_attachment
from domain.folders import FolderDTO, FolderNotFound, get_folder
from domain.tags import TagDTO, TagNotFound, get_tag
from domain.works import WorkNotFound, get_work

#: 「URL 里那一截 ↔ library_id」和「这是不是他的库」都搬去 `app/shell/liburl` 了
#: （2026-10-30）：待处理栈那两条动作路由也要它，而跨 page import 禁止。
#: 这里只留本地别名——和 `context.py` 的 `_library_url`、`_tag_color_class` 同一个写法。
_parse_library_id = library_id_from_segment
_require_library = require_library


def _require_work_in_library(session, library_id: int, work_id: int):
    """features/organizing 的批量操作自己做了跨库 work_id 校验
    （`_check_work_scope`），但 features/annotating 的 `set_work_note` /
    `update_metadata` 都只认 work_id、从不核对它是不是真的属于传入的
    `library_id`——两者都是直接拿 work_id 查/改行，`library_id` 参数只用来
    给新建的笔记行或重复扫描定范围，不是访问控制。所以这个检查必须留在
    页面这一层，否则账号 A 能对着自己的文库 URL、拿一个属于账号 B 的
    work_id 去改 B 的笔记/元数据。
    """
    try:
        work = get_work(session, work_id)
    except WorkNotFound:
        raise HTTPException(status_code=404, detail="文献不存在") from None
    if work.library_id != library_id:
        raise HTTPException(status_code=404, detail="文献不存在或不属于这个文库") from None
    return work


def _require_tag_in_library(session, library_id: int, tag_id: int) -> TagDTO:
    """和 `_require_folder_in_library` 同一类问题：`domain.tags` 的
    `rename_tag`/`set_tag_color`/`delete_tag` 签名里**都没有 `library_id`**，
    只认 tag_id。不在这里核一遍的话，账号 A 对着自己的文库 URL、拿一个属于
    账号 B 的 tag_id 就能改掉 B 的标签（删标签还会连带摘掉 B 那些文献上的
    关联，而且没法撤销）。

    ★ 这里**不过滤停用的标签**（`get_tag` 按 id 取，不管 enabled）：这个守卫
    只回答"这东西归不归你"。侧栏本来就不渲染停用的标签，所以正常路径上根本
    点不到它们；而硬在这里拦一道只会让"一张过期的页面"收到一个看不懂的 404。
    """
    try:
        tag = get_tag(session, tag_id)
    except TagNotFound:
        raise HTTPException(status_code=404, detail="标签不存在") from None
    if tag.library_id != library_id:
        raise HTTPException(status_code=404, detail="标签不存在或不属于这个文库") from None
    return tag


def _require_folder_in_library(session, library_id: int, folder_id: int) -> FolderDTO:
    """`domain.folders` 的 `rename_folder`/`move_folder`/`delete_folder` 签名里
    **根本没有 `library_id`**——只认 folder_id，从不核对这个文件夹和调用方说的
    那个库是不是同一个。和 `_require_work_in_library` 是同一类问题，必须留在
    页面这一层，否则账号 A 对着自己的文库 URL、拿一个属于账号 B 的 folder_id
    就能改 B 的文件夹树。
    """
    try:
        folder = get_folder(session, folder_id)
    except FolderNotFound:
        raise HTTPException(status_code=404, detail="文件夹不存在") from None
    if folder.library_id != library_id:
        raise HTTPException(status_code=404, detail="文件夹不存在或不属于这个文库") from None
    return folder


def _require_attachment_in_library(session, library_id: int, attachment_id: int) -> AttachmentDTO:
    """`features.uploading.download_attachment`/`remove_attachment` 都只认
    `attachment_id`，连 `work_id` 都不查——和 `_require_work_in_library` 同
    一类问题，必须在页面层补上，否则账号 A 能对着自己的文库 URL、拿一个
    属于账号 B 的 attachment_id 去下载/删除 B 的附件。
    """
    try:
        attachment = get_attachment(session, attachment_id)
    except AttachmentNotFound:
        raise HTTPException(status_code=404, detail="附件不存在") from None
    if attachment.library_id != library_id:
        raise HTTPException(status_code=404, detail="附件不存在或不属于这个文库") from None
    return attachment


