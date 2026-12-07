"""`app/api/extension` 内部共用的归属校验，不对外导出。

`app/pages/library/guards._require_work_in_library` 是页面层私有的，`app/api`
不能跨包 import 它（和 `app/pages/settings/page.py` 文件头那条"安全"注释
说的是同一类问题：拿 work_id/connection_id 操作前必须确认它真的属于当前
账号）。这里是 `app/api/extension` 这一层自己的同一份检查，只写一次，
`ai.py`/`attachments.py` 共用。
"""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.orm import Session

from domain.libraries import default_library_for_account
from domain.tags import list_tags_for_work, list_work_tags
from domain.works import WorkDTO, get_work
from infra.db import bind_library


def require_work_in_account_library(session, account_id: int, work_id: int) -> WorkDTO:
    """`get_work` 本身不认账号——没这一步，账号 A 的令牌就能读/改账号 B 的文献。"""
    library = default_library_for_account(session, account_id)
    bind_library(session, library.id)
    work = get_work(session, work_id)
    if work.library_id != library.id:
        raise HTTPException(status_code=404, detail="work not found")
    return work


def current_tags_for_work(session: Session, work_id: int) -> list[dict]:
    """这篇文献现在的全部标签，带 `ai` 标记——和卡片 `card.ai_tag_ids` 同一条
    判断（`WorkTag.origin == "ai"`）。`ai.py`（点评/打标签结果）和
    `attachments.py`（纯查当前标签，不触发任何 LLM 调用）共用同一份数据，
    popup 的勾选框、卡片的 ✨ 读的也是这一份，不是分叉的几套。
    """
    ai_tag_ids = {link.tag_id for link in list_work_tags(session, work_id) if link.origin == "ai"}
    return [
        {"id": tag.id, "name": tag.name, "ai": tag.id in ai_tag_ids}
        for tag in list_tags_for_work(session, work_id)
    ]


__all__ = ["current_tags_for_work", "require_work_in_account_library"]
