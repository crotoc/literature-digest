"""app/api/extension/fulltext — 全文下载的命令循环。

**浏览器扩展是第二个客户端，不是 feature**（见 refs/v2-module-architecture.md
「页面梳理③」）。它存在的唯一理由是：服务器控制不了用户本地的浏览器，而出版商
认证、机构 SSO、Cloudflare/验证码、实际取件都必须发生在那台浏览器里。

所以**编排全在服务端**（`features/fulltext` 的状态机），扩展无状态：它被浏览器
杀掉也无所谓，重连问一句"我该干什么"即可。这一层只做三件事：认证、把请求转给
feature、把结果翻成 JSON。**这里不许有状态机分支，也不许碰任何 models/SQL**
——以前这个文件直接 `session.query(Job)`、还 branch 在 `job.status == "resolving"`
这种根本不存在的状态值上（`domain/jobs` 只有五个 status），并且读 `job.source_url`
（Job 表没有这列，一调就 AttributeError）。

扩展的能力面只有四条原语 + 一个"没事干"：
  open_hidden / open_visible / close_tab / fetch / prompt_sso / done / fail / wait
"""

import uuid

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_api_account
from app.api.extension._guards import require_work_in_account_library
from app.shell.deps import blob_store, db
from features.fulltext import (
    cancel_fulltext_job,
    initiate_fulltext_download,
    list_pending_for_extension,
    next_command_for_job,
    record_observation,
    record_upload,
)
from features.uploading import rename_attachment_to_template

router = APIRouter(prefix="/fulltext", tags=["fulltext"])


class ObservationPayload(BaseModel):
    """扩展上报的页面观察：**只有元数据，没有 cookie、没有页面正文**。

    这条边界是协议的一部分，不是实现细节——服务端不接收学校代理 Cookie、
    密码或 MFA 信息（见 refs/fulltext-job-browser-context.md）。
    """

    url: str
    title: str | None = None
    # **新增字段要加在这里**，不然就被悄悄丢掉了：这个模型是一张白名单（这正是
    # 它存在的意义——保证只有元数据能进来），但也意味着扩展报了一个这里没声明的
    # 字段时，服务端收到的是 `None`，状态机照着"没有这条信息"去判。`is_pdf` 漏了
    # 一轮就是这么白跑的（卡片上冒出假的"需要机构登录"）。
    is_pdf: bool = False
    has_captcha: bool = False
    has_password_field: bool = False
    has_auth_prompt: bool = False
    # 出版商页面上明写着"没有访问权限"（命中那一家的 `pdf_restricted_sigs`，词表在
    # extension/publisher_rules.js）。**和 has_auth_prompt 分开**：要登录是登一次就通，
    # 没权限是登了也没用 → 服务端直接收尾成 access_restricted，不吊着等人点。
    has_paywall: bool = False
    # 挡路的是哪一家、要不要人动手。`challenge_mode` 取 interactive /
    # non_interactive / unknown：**只有 interactive 才值得把页面推到用户面前**，
    # 其余扩展自己在后台标签页里就能解掉（见计划 §18.11）。扩展没撞上检测器表里
    # 任何一家时是 None——那时 `has_captcha` 可能仍是 True（词表启发式命中）。
    challenge_type: str | None = None
    challenge_mode: str | None = None
    found_pdf_links: list[str] = []


class CommandResponse(BaseModel):
    """下一步命令。字段形状对齐 `adapters/fetchers/extension.Command`。

    ★ **这个模型是一张白名单**（和 `ObservationPayload` 同一条教训）：
    `next_command_for_job` 往 `Command` 里加的字段，这里没声明就会被
    `CommandResponse(...)` 的显式关键字参数悄悄漏掉——`watch_pattern` 就是这么
    丢的（2026-11-09 实测：`features/fulltext/service.py` 一直在算它，这里
    一直没收，`extension/background.js` 的 `TAB_WATCHES` 于是从来没被真正订阅
    过，标签页事件驱动的快路径形同虚设，一直在悄悄退化成"等 5 分钟耐心钟判
    超时"）。新增字段要同时改这里和下面 `next_command` 里的构造调用，两处都漏
    一个都不行。
    """

    op: str
    url: str | None = None
    req_id: str | None = None
    reason: str | None = None
    hint: str | None = None
    watch_pattern: str | None = None
    challenge_type: str | None = None


class PendingJobResponse(BaseModel):
    """一条等扩展接手的任务。"""

    job_id: int
    work_id: int
    library_id: int
    title: str
    source_url: str
    reason: str


@router.get("/pending")
async def pending_jobs(
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> list[PendingJobResponse]:
    """扩展开工时先问"有什么活"。

    扩展是**主动拉**的：服务端不推、不保持连接。串行领任务就够了——只有一个
    浏览器、人也只有一双眼，并发没有意义（见架构文档「批量下载」那段）。
    """
    return [
        PendingJobResponse(
            job_id=job.job_id,
            work_id=job.work_id,
            library_id=job.library_id,
            title=job.title,
            source_url=job.source_url,
            reason=job.reason,
        )
        for job in list_pending_for_extension(session, account_id=auth["account_id"])
    ]


@router.get("/next")
async def next_command(
    job_id: int,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> CommandResponse:
    """问下一步做什么。决策全在 `features/fulltext.next_command_for_job`。"""
    command = next_command_for_job(session, job_id, account_id=auth["account_id"])
    return CommandResponse(
        op=command.op,
        url=command.url or None,
        req_id=command.req_id or str(uuid.uuid4()),
        reason=command.reason or None,
        hint=command.hint or None,
        watch_pattern=command.watch_pattern or None,
        challenge_type=command.challenge_type or None,
    )


@router.post("/observe")
async def observe(
    job_id: int,
    payload: ObservationPayload,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> dict:
    """上报页面观察。"看到的算不算 gotcha"由服务端的纯函数判定，不在扩展里。"""
    try:
        record_observation(
            session, job_id, payload.model_dump(), account_id=auth["account_id"]
        )
    except ValueError as error:
        # 归属不符和"这条 job 没有 trace"都是 ValueError；对扩展来说都是
        # "这个 job 你别管了"，不细分（细分就等于告诉对方哪些 id 存在）。
        raise HTTPException(status_code=404, detail=str(error)) from None
    return {"status": "ok"}


@router.post("/upload")
async def upload(
    job_id: int,
    file: UploadFile = File(...),
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
    store=Depends(blob_store),
) -> dict:
    """回传扩展在本地取到并校验过的 PDF 字节。

    服务端这边会再过一遍 `caps/fileprobe`（magic + 大小 + 类型）：扩展那边的
    校验是为了早点失败，不能当成可信输入。
    """
    file_bytes = await file.read()
    try:
        attachment_id = record_upload(
            session,
            job_id,
            file_bytes,
            file.filename or "unknown.pdf",
            store,
            account_id=auth["account_id"],
        )
    except ValueError as error:
        # 归属不符/job 不存在——和 /observe 同一条纪律：对扩展来说都是"这个
        # job 你别管了"，不细分。
        #
        # ★ 这里原来是 `except Exception`，连着下面 `rename_attachment_to_template`
        #   一起包：字节已经校验过、附件已经挂上、`record_upload` 自己的 commit
        #   也已经落盘**之后**，改名这一步出的任何异常（bug、锁超时……）都会被
        #   这里吞掉、回扩展一句"failed"——而那次上传其实已经成功了。收紧成
        #   只包 `record_upload` 这一次调用、只认 `ValueError`（`record_upload`
        #   唯一会抛的业务异常），让改名步骤真实的异常原样穿到全局异常处理去
        #   （500，日志里能看见），不会再被误报成"upload failed"。
        return {"status": "failed", "reason": str(error)}

    #: 扩展这条路也要按模板改名——三条取件入口同一个行为。
    #: （和 app/pages/library 那两处是同一个调用，但这两个包之间不许互相
    #: import，所以是各自调同一个 feature 函数，不是共享一段胶水。）
    #: `attachment_id` 可能是 `None`（trace 没了 / 校验不过）——
    #: `rename_attachment_to_template` 自己的契约就是收 `None` 原样返回
    #: `None`，不用在这里先判一遍。
    rename_attachment_to_template(
        session, attachment_id, account_id=auth["account_id"]
    )
    return {"status": "success"}


class StartResponse(BaseModel):
    status: str
    reason: str | None = None
    attachment_id: int | None = None


@router.post("/start")
async def start(
    work_id: int,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
    store=Depends(blob_store),
) -> StartResponse:
    """面板里"下载全文"按钮——和卡片上「在线查找 PDF」**同一条调用**
    （`initiate_fulltext_download`），只是入口从网页按钮换成扩展面板按钮。
    这个请求同步跑完直取那一段；撞墙转给扩展接手时，接手的是同一个扩展
    的 `/pending` 轮询，不是这个请求本身继续等。
    """
    work = require_work_in_account_library(session, auth["account_id"], work_id)
    outcome = initiate_fulltext_download(
        session,
        account_id=auth["account_id"],
        library_id=work.library_id,
        work_id=work_id,
        blob_store=store,
    )
    rename_attachment_to_template(session, outcome.attachment_id, account_id=auth["account_id"])
    return StartResponse(status=outcome.status, reason=outcome.reason, attachment_id=outcome.attachment_id)


@router.post("/cancel")
async def cancel(
    job_id: int,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> dict:
    """扩展侧放弃这条任务（用户关掉了提示 / 不想取了）。"""
    try:
        cancel_fulltext_job(session, job_id, account_id=auth["account_id"])
    except ValueError:
        raise HTTPException(status_code=404, detail="job not found") from None
    return {"status": "ok"}


__all__ = ["router"]
