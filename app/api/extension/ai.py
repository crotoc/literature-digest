"""app/api/extension/ai — AI 总结/打标签的第二入口。

和 `fulltext.py`/`works.py` 同一条纪律：认证 → 转发给 `features/ai_enrichment`
→ 翻译成 JSON。单篇点评本来就是同步调用（`review_work`/`tag_work` 内部
直接打一次 LLM 请求，不经 worker 队列——批量才排队，见该 feature 的
`enqueue_bulk_review` 文档字符串），所以**没有 job 轮询**，一次请求就是
结果，不是"提交任务再问状态"。

`AiEnrichmentError`/`WorkNotFound` 都是 `infra.errors.AppError` 子类，
`app/shell/middleware.py` 已经统一转成 JSON 错误响应，这里不用再包一层
try/except。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_api_account
from app.api.extension._guards import current_tags_for_work, require_work_in_account_library
from app.shell.deps import ai_llm_resolve, ai_llm_transport, db
from domain.ai_reviews import SectionNotFound, get_section, list_sections, save_section_body
from features.ai_enrichment import (
    NO_AI_PROFILE_ERROR,
    ReviewResult,
    TagResult,
    default_ai_profile_id,
    review_work,
    tag_work,
)

router = APIRouter(prefix="/ai", tags=["extension-ai"])


class AssessResponse(BaseModel):
    work_id: int
    tags: list[dict]
    sections: list[dict]


class TagResponse(BaseModel):
    work_id: int
    tags: list[dict]


class SectionsResponse(BaseModel):
    work_id: int
    sections: list[dict]
    #: 和 `assess`/`tag` 的 `tags` 同一份数据（`_guards.current_tags_for_work`）
    #: ——popup 打开"已经点评过，点一下就直接看结果"这条路时，一次请求同时
    #: 要小节和标签，不用再多发一趟。
    tags: list[dict]


class SaveSectionPayload(BaseModel):
    body: str


def _require_ai_profile(session: Session, account_id: int) -> int:
    connection_id = default_ai_profile_id(session, account_id=account_id)
    if connection_id is None:
        raise HTTPException(status_code=400, detail=NO_AI_PROFILE_ERROR)
    return connection_id


@router.post("/assess")
async def assess(
    work_id: int,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
    transport=Depends(ai_llm_transport),
    resolve=Depends(ai_llm_resolve),
) -> AssessResponse:
    """对一篇文献跑一次 AI 点评（产出小节 + 标签）。

    `transport`/`resolve` **必须**走 `Depends(...)`，不能在函数体里直接调用
    ——测试靠 `app.dependency_overrides` 换成 `httpx.MockTransport`，直接调用
    绕过了这条换装的钩子，会真的打一次网络请求（和 `ai_llm_transport()` 自己
    的文档字符串那条安全规则同一个道理）。
    """
    work = require_work_in_account_library(session, auth["account_id"], work_id)
    connection_id = _require_ai_profile(session, auth["account_id"])
    result: ReviewResult = review_work(
        session,
        account_id=auth["account_id"],
        library_id=work.library_id,
        work_id=work_id,
        connection_id=connection_id,
        transport=transport,
        resolve=resolve,
    )
    session.commit()
    return AssessResponse(
        work_id=result.work_id,
        tags=current_tags_for_work(session, work_id),
        sections=[{"heading": s.heading, "body": s.body} for s in result.sections],
    )


@router.post("/tag")
async def tag(
    work_id: int,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
    transport=Depends(ai_llm_transport),
    resolve=Depends(ai_llm_resolve),
) -> TagResponse:
    """只打标签、不点评——和 `assess`（`review_work`）是卡片上两个独立按钮
    对应的两条路径（2026-11-10 用户确认两条并存），这里是它在扩展侧的
    对应入口。不产出 `sections`，返回形状和 `assess` 的标签部分一致，popup
    用同一套 UI 渲染。"""
    work = require_work_in_account_library(session, auth["account_id"], work_id)
    connection_id = _require_ai_profile(session, auth["account_id"])
    result: TagResult = tag_work(
        session,
        account_id=auth["account_id"],
        library_id=work.library_id,
        work_id=work_id,
        connection_id=connection_id,
        transport=transport,
        resolve=resolve,
    )
    session.commit()
    return TagResponse(work_id=result.work_id, tags=current_tags_for_work(session, work_id))


@router.get("/sections")
async def sections(
    work_id: int,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> SectionsResponse:
    """查当前已经点评出来的小节，不重新点评——popup 里"已经点评过，点一下
    就直接看结果"那条路用这个，不是再打一次 LLM 请求。"""
    require_work_in_account_library(session, auth["account_id"], work_id)
    rows = list_sections(session, work_id=work_id)
    return SectionsResponse(
        work_id=work_id,
        sections=[{"id": s.id, "heading": s.heading, "body": s.body} for s in rows],
        tags=current_tags_for_work(session, work_id),
    )


@router.post("/sections/{section_id}/save")
async def save_section(
    work_id: int,
    section_id: int,
    payload: SaveSectionPayload,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> dict:
    """保存 popup 里编辑过的一节——和卡片 `ai-sections/{id}/save` 走的是
    同一个底层函数 `domain.ai_reviews.save_section_body`。归属校验两道，
    和页面那条路同一个理由（`section_id` 从客户端来，不可信）：这一篇是不是
    你库里的，以及这一节是不是这一篇的。"""
    require_work_in_account_library(session, auth["account_id"], work_id)
    try:
        section = get_section(session, section_id)
    except SectionNotFound:
        raise HTTPException(status_code=404, detail="没有这一节") from None
    if section.work_id != work_id:
        raise HTTPException(status_code=404, detail="没有这一节")
    save_section_body(session, section_id, body=payload.body)
    session.commit()
    return {"status": "ok"}


__all__ = ["router"]
