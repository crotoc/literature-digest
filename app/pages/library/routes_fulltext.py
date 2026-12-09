"""全文下载：发起、人工介入后继续、卡片状态轮询。

编排全在 `features.fulltext` 的状态机里，这里只做归属校验 + 转发。
`/fulltext/states` 是给卡片上那几个字做局部刷新的，不整页重渲染。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Query
from fastapi.responses import JSONResponse, RedirectResponse

from app.pages.library.guards import _require_library, _require_work_in_library
from app.pages.library.state import (
    ListState,
    _back_to_list,
    _back_to_list_with_error,
    _back_to_list_with_notice,
    list_state,
)
from app.shell.deps import blob_store, current_account, current_account_or_api, db
from domain.accounts import AccountDTO
from domain.attachments import list_attachments_for_work
from features.fulltext import initiate_fulltext_download, latest_states_for_works, request_resume
from features.uploading import rename_attachment_to_template

router = APIRouter()


@router.post("/l/{slug_and_id}/works/{work_id}/fulltext/initiate")
def initiate_fulltext_download_route(
    slug_and_id: str,
    work_id: int,
    source_url: str = Form(""),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account_or_api),
    session=Depends(db),
    store=Depends(blob_store),
) -> RedirectResponse:
    """卡片上「Add PDF ▾ → 在线查找 PDF」：跑完整条流水线（推导候选 →
    下载 → 落 blobstore → 挂附件），**在这个请求里同步做完**
    （`features/fulltext` 的模块注释说明了为什么不排队：没有后台 worker）。

    `source_url` 留空就按这篇已有的 DOI/PMID 推导——卡片上那个菜单项不让
    用户填 URL。附件面板里手填来源 URL 的老入口还在，它会带着 `source_url`
    走同一条路由。

    成功/失败都是重定向回列表 + 一条提示，不是 4xx：取不到 PDF 是"这次没
    取到"（付费墙、没有 OA 版本、没有标识符），不是页面坏了。和
    `refresh_metadata_route` 同一套处理方式。

    ★ 认证改成 `current_account_or_api`（见其头注释）：带 `Authorization:
    Bearer <token>` 调这条路由也认——单篇取件 + 下面那条 `resume` 是自动化
    下载流水线必须触达的两步，`app/api/v1` 的 `cmd=fulltext` 只有批量入口，
    撞墙即判失败，不会像这条单篇路由一样在卡片上留出"去解决"的余地。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)

    outcome = initiate_fulltext_download(
        session,
        account_id=account.id,
        library_id=library_id,
        work_id=work_id,
        blob_store=store,
        source_url=source_url.strip() or None,
        # 手填了来源 URL = 用户明确要换个来源重取，哪怕已经有 PDF 也要取；
        # 卡片菜单那条（不填 URL）才按"已经有 PDF 就跳过"处理。
        skip_if_has_pdf=not source_url.strip(),
    )
    #: ★ 取件模块**不认识命名模板**（它要读就得 import features/uploading，
    #: 而 features 之间零互依赖）。按模板改名是**后置**的一步，由 app 层来接
    #: ——跨 feature 的组合本来就是 app 的职责（§25.4）。
    #: 取件有三个入口（这里、批量、扩展回传），三处都要接；漏掉任何一个的
    #: 症状都是"那条路取回来的 PDF 不按模板命名"，而没有任何一步会报错。
    rename_attachment_to_template(session, outcome.attachment_id, account_id=account.id)

    if outcome.status == "failed":
        return _back_to_list_with_error(
            slug_and_id, state,
            error=f"没有取到 PDF：{outcome.reason}",
        )
    if outcome.status == "awaiting_extension":
        return _back_to_list_with_notice(
            slug_and_id, state,
            notice=f"{outcome.reason}。打开装了扩展的浏览器就会自动继续；"
            "要是撞上人机验证或机构登录，这张卡片上会出现一个按钮，点了才会把页面打开给你。",
        )
    return _back_to_list(slug_and_id, state)


@router.post("/l/{slug_and_id}/works/{work_id}/fulltext/{job_id}/resume")
def resume_fulltext_job_route(
    slug_and_id: str,
    work_id: int,
    job_id: int,
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account_or_api),
    session=Depends(db),
) -> RedirectResponse:
    """卡片上「去解决」/「去登录」：告诉扩展"现在可以抢我的窗口了"。

    **这是唯一能让扩展把标签页弹到用户面前的入口。** 没有它，撞上验证码的
    任务会一直停在卡片上等着——验证码只有人能解，没人表示"我现在要解"之前
    自己跳出来只是打断他（Paperpile 的 `Not signed in to proxy` 也是就地给
    个可点的提示，不抢窗口）。

    状态机本身在 `features/fulltext.request_resume` 里，这里只做"是不是你的
    库、是不是你的文献"这两道校验再转发——和这一层其它路由一样不碰 job 表。

    ★ 同样改成 `current_account_or_api`——见 `initiate_fulltext_download_route`
    的头注释，这条是那条流水线的另一半，不能只改一处。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    _require_work_in_library(session, library_id, work_id)

    try:
        notice = request_resume(session, job_id, account_id=account.id)
    except ValueError as exc:  # 不是你的 job（_require_owned 不区分"没有"和"不是你的"）
        raise HTTPException(status_code=404, detail=str(exc)) from None
    return _back_to_list_with_notice(
        slug_and_id, state, notice=notice
    )


@router.get("/l/{slug_and_id}/fulltext/states")
def fulltext_states_route(
    slug_and_id: str,
    work_ids: str = Query(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
) -> JSONResponse:
    """卡片上那一小块取件状态的实时数据源。

    **这不是"把批量操作改成 AJAX"**（那条还在 TODO 清单里，是整页的事）。这里
    只有一个很窄的理由：取件是唯一一条**跑在用户视线之外、要几十秒到几分钟**
    的流程，没有它用户只能盯着一个不动的"正在取…"猜现在到哪了——他的原话是
    "我都不知道你进行哪一步也不知道错误在哪里"。页面每几秒拉一次这一个接口，
    只改那几个 `<span>` 的字，不动页面其它任何部分。

    返回的是 `features/fulltext` 已经算好的那份状态，这一层不加判断。
    """
    if account is None:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    _require_library(session, account.id, slug_and_id)
    wanted = [int(piece) for piece in work_ids.split(",") if piece.strip().isdigit()]
    states = latest_states_for_works(session, account_id=account.id, work_ids=wanted)

    payload = {}
    for work_id in wanted:
        state = states.get(work_id)
        # 取到了之后卡片上那个 `Add PDF ▾` 要变成 `PDF`，不能等用户自己刷新页面。
        # 只对**客户端还在跟的那几篇**查附件（页面只把没有 PDF 的卡片报上来），
        # 所以这不是每 4 秒给整页文献各查一次。
        attachments = list_attachments_for_work(session, work_id)
        pdf = next(
            (a for a in attachments if a.content_type == "application/pdf"),
            None,
        )
        payload[str(work_id)] = {
            "state": (
                {
                    "job_id": state.job_id,
                    "reason": state.reason,
                    "status": state.status,
                    "label": state.label,
                    "kind": state.kind,
                    "needs_human": state.needs_human,
                    "can_retry": state.can_retry,
                    # 刻意**不**回 `is_in_flight`（原来叫 `is_running`）：页面上的
                    # JS 一个字都没读过它，而它恰好是 2026-10-30 加 `blocked` 时
                    # 定义变了的那个字段。不读的字段不往外发。
                    # `is_settling` 相反——JS 要靠它决定「还在动的这几步指纹每轮都变」，
                    # 好盯着 `fetching` 落定，不再卡在「扩展正在打开文章页」上（§16.3）。
                    "is_settling": state.is_settling,
                    "is_failure": state.is_failure,
                    "updated_at": state.updated_at,
                    # `[[step_id, 短句], ...]`，新的在后，见 `_recent_step_labels`。
                    "trail": [[step_id, text] for step_id, text in state.trail],
                }
                if state is not None
                else None
            ),
            "pdf": (
                {
                    "attachment_id": pdf.id,
                    "filename": pdf.filename,
                    "url": f"/l/{slug_and_id}/works/{work_id}/attachments/{pdf.id}/view",
                }
                if pdf is not None
                else None
            ),
            # 图标行上那个 📎 的数字角标也要跟着变。**不给这个数，卡片就会半新半旧**：
            # 右端已经是 `PDF` 按钮了，左边的 📎 还没有角标，要等用户整页刷新才对上
            # （用户一眼看出来的）。
            "attachment_count": len(attachments),
        }
    return JSONResponse(payload)
