"""用 Microsoft Graph 发 Outlook / Microsoft 365 邮件（OAuth，不用 SMTP 密码）。

微软 365 默认关了 SMTP 密码认证，所以走 `POST /me/sendMail`。令牌从哪来（设备码登录、
刷新）不是这个模块的知识：调用方把一个现成的 access token 传进来。

不 import domain/features（lint 规则 2）。异常消息不含令牌。信是以登录的那个邮箱的
名义发出的，Graph 不允许随便改发件人。
"""

from __future__ import annotations

from collections.abc import Sequence

import httpx

from adapters.delivery.smtp import MAX_RECIPIENTS, SmtpError, _clean_address
from caps.probe import ProbeResult, fail, ok

#: 设备码登录要的权限。`User.Read` 用来读出登录的是哪个邮箱。
SCOPE = "User.Read Mail.Send offline_access"
GRAPH = "https://graph.microsoft.com/v1.0"
TIMEOUT_SECONDS = 20


class GraphAuthRejected(SmtpError):
    """令牌被拒（过期/权限不够）。调用方据此换一个新令牌重试一次。"""


def _explain(response: httpx.Response) -> str:
    try:
        error = response.json().get("error", {})
        code, message = str(error.get("code", "")), str(error.get("message", ""))[:160]
    except (ValueError, AttributeError):
        code, message = "", ""
    if response.status_code == 403 or code in ("ErrorAccessDenied", "Authorization_RequestDenied"):
        return (f"微软拒绝了发信（{response.status_code}）：应用还没有「Mail.Send」权限，或你的组织不允许。"
                "到 Entra 管理中心 → 应用注册 → 这个应用 → API 权限，添加 Microsoft Graph 的委托权限 Mail.Send，"
                "然后在设置里重新连接 Outlook")
    return f"微软发信失败（{response.status_code} {code}）{message}"


def _request(method: str, path: str, token: str, *, json=None, transport=None) -> httpx.Response:
    try:
        with httpx.Client(timeout=TIMEOUT_SECONDS, transport=transport) as client:
            return client.request(method, f"{GRAPH}{path}", json=json, headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as exc:
        raise SmtpError(f"连不上微软邮件服务：{type(exc).__name__}") from exc


def whoami(token: str, *, transport=None) -> str:
    """登录的是哪个邮箱。"""
    response = _request("GET", "/me?$select=mail,userPrincipalName", token, transport=transport)
    if response.status_code == 401:
        raise GraphAuthRejected("微软拒绝了这个令牌（401）")
    if response.status_code != 200:
        raise SmtpError(_explain(response))
    body = response.json()
    return str(body.get("mail") or body.get("userPrincipalName") or "")


def send(token: str, *, to_addrs: Sequence[str], subject: str, body: str, transport=None) -> None:
    recipients = [_clean_address(addr) for addr in to_addrs]
    if not recipients:
        raise SmtpError("至少要一个收件人")
    if len(recipients) > MAX_RECIPIENTS:
        raise SmtpError(f"一封信最多 {MAX_RECIPIENTS} 个收件人")
    subject = " ".join((subject or "").split())
    payload = {
        "message": {
            "subject": subject,
            "body": {"contentType": "Text", "content": body},
            "toRecipients": [{"emailAddress": {"address": addr}} for addr in recipients],
        },
        "saveToSentItems": True,
    }
    response = _request("POST", "/me/sendMail", token, json=payload, transport=transport)
    if response.status_code == 401:
        raise GraphAuthRejected("微软拒绝了这个令牌（401）")
    if response.status_code not in (200, 202):
        raise SmtpError(_explain(response))


def check(token: str, *, transport=None) -> ProbeResult:
    """不发信：只确认令牌有效，并读出登录的邮箱。"""
    try:
        address = whoami(token, transport=transport)
    except SmtpError as exc:
        return fail(str(exc))
    return ok(f"Outlook 连接正常（{address}）", address=address)
