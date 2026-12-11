"""分享：从当前选中铸一条公开链接，以及撤销已经发出去的链接。

两条路由，一条给 JSON、一条走普通表单重定向，这个不对称是刻意的：

- **铸造回 JSON**：明文令牌只存在这一次（入库的是哈希，见
  `domain/shares/README.md`），必须当场塞进页面上那个只读输入框让用户
  复制。走 303 重定向的话，要么把令牌拼进 URL（于是它进了浏览器历史、
  Referer 和服务器访问日志），要么就丢了。**令牌不进 URL** 这一条，比
  "和别的路由写法一致"重要。
- **撤销走普通表单**：没有任何只此一次的东西要带回来，和页面上其它写
  操作一样整页刷新回列表即可。

真正的权限判断全在 `domain/shares` 和 `features/sharing`，这一层只做
"这个库是不是你的"（`_require_library`）和把选中展开成 id 列表。

**邮件发送也在铸造那一刻做**，不是另一条路由：明文令牌只存在于
`create_share` 返回的那一瞬间，信里要写的就是它。另开一条"把第 N 条
链接发给某人"的路由是做不到的——那时候明文已经没了。

信的文案（主题/正文）写在这一层，不在 `features/mail_delivery` 里：
features 之间禁止互相 import（lint 规则 4），所以那个模块不认识"分享"
这件事，它只提供"把这段文字发给这些人"。而文案本来就是用户可见的东西，
属于页面层。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app.pages.library.guards import _require_library
from app.pages.library.state import ListState, _back_to_list, _back_to_list_with_error, list_state
from app.shell.deps import current_account, db
from domain.accounts import AccountDTO
from domain.folders import FolderNotFound
from domain.shares import EmptyShare, ShareNotFound, ShareTooLarge, create_share, revoke_share
from domain.tags import TagNotFound
from features.library_browse import resolve_selection
from features.mail_delivery import MailNotConfigured, SmtpError, parse_recipients, send_mail

router = APIRouter()


def share_url(request: Request, token: str) -> str:
    """把令牌拼成给人复制的那条绝对地址。

    用 `request.base_url` 而不是配置里写死的站点地址：这个项目在 dev 下
    是裸 http 的某个端口，没有"正式域名"这个配置项，而用户要复制的就是
    他现在正在用的那个地址。
    """
    return str(request.base_url).rstrip("/") + f"/s/{token}"


#: 信的主题。收件人收到的第一行字，所以要说清是谁、分享了什么——
#: 用户名而不是邮箱（和公开页同一条规矩：邮箱是账号的联系方式，不该因为
#: 对方分享了几篇文献就交出去）。
def _mail_subject(sender: str, work_count: int) -> str:
    return f"{sender} 分享了 {work_count} 篇文献"


def _mail_body(sender: str, work_count: int, url: str, note: str) -> str:
    """纯文本正文。

    **链接单独占一行、前后留空行**：各家邮件客户端的自动识别都靠这个，
    和标点贴在一起的链接经常被截断。附言放在链接**前面**——收件人要先
    知道这是什么，再决定点不点。
    """
    lines = [f"{sender} 通过文献库给你分享了 {work_count} 篇文献。"]
    if note:
        lines += ["", note]
    lines += [
        "",
        url,
        "",
        "这条链接不需要登录就能打开，拿到它的人都能看。不想再公开时，"
        "分享者可以在文献库页的 Share 面板里撤销它。",
    ]
    return "\n".join(lines)


def _send_share_mail(
    session,
    *,
    account,
    recipients: list[str],
    work_count: int,
    url: str,
    note: str,
) -> str | None:
    """把链接发出去。成功返回 `None`，失败返回**给人看的那句话**。

    ★ 发信失败**不回滚铸造**：链接已经建好并且立刻生效了，把整个请求判成
    失败会留下一条用户看不见、却真的能打开的分享。所以这里把错误当成
    "链接给你了，但邮件没发出去"回给页面，让用户自己复制着发——这比
    "看起来什么都没发生，其实多了一条活链接"诚实得多。
    """
    sender = account.username
    try:
        send_mail(
            session,
            account_id=account.id,
            to_addrs=recipients,
            subject=_mail_subject(sender, work_count),
            body=_mail_body(sender, work_count, url, note),
        )
    except MailNotConfigured as error_detail:
        return str(error_detail)
    except SmtpError as error_detail:
        return f"邮件没发出去：{error_detail}"
    return None


@router.post("/l/{slug_and_id}/share")
def create_share_route(
    request: Request,
    slug_and_id: str,
    work_ids: list[int] = Form([]),
    selection_mode: str = Form("explicit"),
    include_files: bool = Form(False),
    include_notes: bool = Form(False),
    email_to: str = Form(""),
    email_message: str = Form(""),
    email_copy_to_me: bool = Form(False),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """铸一条新链接，回 JSON `{url, work_count, include_files, include_notes}`。

    两个开关在**铸造那一刻**定死，之后改不了：一条已经发出去的链接，它的
    权限不该在收件人背后变。要换权限就撤掉重铸——这点和真实 Paperpile
    不同（它的开关是改当前这条），刻意的，理由同上。
    """
    if account is None:
        return JSONResponse({"error": "请先登录"}, status_code=401)
    library_id = _require_library(session, account.id, slug_and_id)

    if selection_mode == "all_filtered":
        try:
            work_ids = resolve_selection(session, library_id=library_id, mode="all_filtered", **state.scope)
        except (ValueError, TagNotFound, FolderNotFound) as error_detail:
            return JSONResponse({"error": str(error_detail)}, status_code=400)
    elif selection_mode != "explicit":
        raise HTTPException(status_code=400, detail=f"不认识的 selection_mode：{selection_mode!r}")
    else:
        # explicit 模式下 id 是从浏览器回来的，必须过一遍库边界校验——
        # `resolve_selection(mode="explicit")` 本来就干这件事（不属于这个
        # 库的静默丢弃）。不校验的话，伪造一个别的库的 id 就能把别人的
        # 文献公开出去。
        work_ids = resolve_selection(session, library_id=library_id, mode="explicit", work_ids=work_ids)

    try:
        minted = create_share(
            session,
            library_id=library_id,
            account_id=account.id,
            work_ids=work_ids,
            include_files=include_files,
            include_notes=include_notes,
        )
    except (EmptyShare, ShareTooLarge) as error_detail:
        return JSONResponse({"error": str(error_detail)}, status_code=400)

    url = share_url(request, minted.token)

    recipients = parse_recipients(email_to)
    if email_copy_to_me and account.email and account.email not in recipients:
        recipients.append(account.email)

    mail_error = None
    if recipients:
        mail_error = _send_share_mail(
            session,
            account=account,
            recipients=recipients,
            work_count=minted.share.work_count,
            url=url,
            note=(email_message or "").strip(),
        )

    return JSONResponse(
        {
            "url": url,
            "work_count": minted.share.work_count,
            "include_files": minted.share.include_files,
            "include_notes": minted.share.include_notes,
            # 发出去了几个人（失败时是 0），以及失败原因。两个都要回：
            # 页面得分得清"发了"和"链接有了但没发出去"。
            "mailed_to": [] if mail_error else recipients,
            "mail_error": mail_error,
        }
    )


@router.post("/l/{slug_and_id}/shares/{share_id}/revoke")
def revoke_share_route(
    slug_and_id: str,
    share_id: int,
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)
    try:
        revoke_share(session, share_id=share_id, library_id=library_id)
    except ShareNotFound:
        return _back_to_list_with_error(slug_and_id, state, error="这条分享链接不存在")
    return _back_to_list(slug_and_id, state)
