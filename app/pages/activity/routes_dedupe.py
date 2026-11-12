"""去重复核的两条动作：合并，或者「不是重复」。

★ **为什么住在 `app/pages/activity/` 而不是 `app/pages/library/`**（2026-10-30）：
唯一的调用方是待处理栈那个 popup，而栈的数据来自 `/activity`（见
`attention.py`）。动作干完之后 popup **重新拉一次 `/activity`** 就得到了新状态，
所以这两条路由不需要回任何页面片段——也就没有理由住在文献库页那边。
而跨 page import 是禁止的，住在 library 的话这两条和它们唯一的数据源就被切开了。

★ **路径一个字没改**（`/l/<slug>-<id>/dedupe/<cid>/{merge,dismiss}`）：搬家是搬
实现，不是搬 URL。`attention.py` 拼出来的链接也就不用跟着变。

★ **回 JSON，不回 303。**以前它们回 303 跳去去重列表页，而那张页面这一轮被删了
（用户：「去重不需要单独一个主页」）。回 JSON 之后 popup 能分清成功和失败——
回 204 的话一次"候选已经被处理过"看起来和成功一模一样。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import JSONResponse

from app.shell.deps import current_account, db
from app.shell.liburl import require_library
from domain.works import list_duplicate_candidates
from features.dedupe_review import bulk_dismiss_candidates, merge_works

router = APIRouter()


def _ok() -> JSONResponse:
    return JSONResponse({"ok": True})


def _nope(message: str) -> JSONResponse:
    #: 200 而不是 4xx：这不是"请求不合法"，是"你要处理的那条已经没了"（多开了一个
    #: 标签页、或者刚在别处处理过）。popup 要把这句话显示出来，而 `fetch` 对 4xx
    #: 不抛异常、调用方照样得读 body——用一个状态码表达两件事没有好处。
    return JSONResponse({"ok": False, "error": message})


@router.post("/l/{slug_and_id}/dedupe/{candidate_id}/dismiss")
def dismiss_candidate_route(
    slug_and_id: str,
    candidate_id: int,
    account=Depends(current_account),
    session=Depends(db),
) -> JSONResponse:
    """「不是重复」：两条都留着，以后不再问。"""
    if account is None:
        return JSONResponse({"ok": False, "error": "请先登录"}, status_code=401)
    library_id = require_library(session, account.id, slug_and_id)

    result = bulk_dismiss_candidates(
        session, account_id=account.id, library_id=library_id, candidate_ids=[candidate_id]
    )
    outcome = result.outcomes[0]
    if outcome.status == "failed":
        return _nope(outcome.reason or "驳回失败")
    return _ok()


@router.post("/l/{slug_and_id}/dedupe/{candidate_id}/merge")
def merge_candidate_route(
    slug_and_id: str,
    candidate_id: int,
    keep: str = Form(...),
    account=Depends(current_account),
    session=Depends(db),
) -> JSONResponse:
    """合并：留 `keep` 那一侧，另一侧的东西（标签/文件夹/附件/笔记）迁过去。

    `keep` 只认 `work` / `candidate`——和候选行上那两列同名，popup 里也是这两个值
    （`index.html` 里有一句注释专门说"别在这儿另起名字"）。
    """
    if account is None:
        return JSONResponse({"ok": False, "error": "请先登录"}, status_code=401)
    library_id = require_library(session, account.id, slug_and_id)

    if keep not in ("work", "candidate"):
        raise HTTPException(status_code=400, detail="keep 必须是 work 或 candidate")

    pending = {
        c.id: c
        for c in list_duplicate_candidates(session, library_id=library_id, status="pending")
    }
    candidate = pending.get(candidate_id)
    if candidate is None:
        return _nope("候选不存在、不属于这个库，或已经被处理过")

    if keep == "work":
        keep_work_id, merge_work_id = candidate.work_id, candidate.candidate_work_id
    else:
        keep_work_id, merge_work_id = candidate.candidate_work_id, candidate.work_id

    try:
        merge_works(
            session, library_id=library_id, keep_work_id=keep_work_id, merge_work_id=merge_work_id
        )
    except ValueError as error:
        return _nope(str(error))
    return _ok()
