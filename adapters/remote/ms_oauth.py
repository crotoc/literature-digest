"""微软账号的「设备码」登录（OAuth 2.0 device authorization grant）和令牌续期。

为什么用设备码：不需要给微软登记回调地址（开发版是 http、没有域名也能用），用户在
https://microsoft.com/devicelogin 输入一个临时码、登录、点同意就行。同一个应用登记同时支持个人账号和
工作/学校账号（`common` 入口）。应用是「公共客户端」，没有密钥；刷新令牌就是长期凭据，调用方要加密保存，
并且**每次续期微软可能给一个新的刷新令牌，要存新的**。

另外支持「跳转登录」（授权码 + PKCE）：点按钮跳到微软登录页，同意后微软带着一次性的 `code` 跳回本站的回调地址，
省掉输码。它要求本站有 https 的公网地址，并且这个回调地址在微软应用里登记过；没条件时仍用设备码。

不 import domain/features（lint 规则 2）。异常消息不含令牌。
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from caps.remotestore import RemoteAuthError, RemoteStoreError, RemoteUnavailable

AUTHORITY = "https://login.microsoftonline.com/common/oauth2/v2.0"
SCOPE = "Files.ReadWrite offline_access"
TIMEOUT_SECONDS = 30
_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


@dataclass(frozen=True)
class DeviceFlow:
    device_code: str          # 只在服务器这边用，不给浏览器
    user_code: str            # 给用户输入的临时码
    verification_uri: str
    expires_at: float         # 过了这个时间码作废（一般 15 分钟）
    interval: int             # 建议的轮询间隔（秒）


@dataclass(frozen=True)
class Tokens:
    access_token: str
    refresh_token: str
    expires_at: float         # access token 过期的时间点（已提前 60 秒）


@dataclass(frozen=True)
class Pending:
    """用户还没在微软页面上点完。`slow_down` = 微软要求放慢轮询。"""

    slow_down: bool = False


def _post(url: str, data: dict[str, str], transport: httpx.BaseTransport | None) -> httpx.Response:
    try:
        with httpx.Client(timeout=TIMEOUT_SECONDS, transport=transport) as client:
            return client.post(url, data=data)
    except httpx.HTTPError as exc:
        raise RemoteUnavailable(f"连不上微软登录服务：{type(exc).__name__}") from exc


_SINGLE_TENANT_HINT = (
    "这个应用只允许你自己组织里的账号登录。到 Entra 管理中心 → 应用注册 → 这个应用 → 身份验证（Authentication）"
    "→ 受支持的账户类型（Supported account types），改成「任何组织目录中的账户和个人 Microsoft 账户」后保存")


def _explain_start_failure(code: str, description: str) -> str:
    if "AADSTS50059" in description or "AADSTS50194" in description or "AADSTS70011" in description:
        return f"{_SINGLE_TENANT_HINT}（{code}）"
    if code in ("invalid_client", "unauthorized_client", "invalid_request"):
        return f"应用 ID 不对，或应用没开「允许公共客户端流」（{code}）{description}"
    return f"微软没有给出登录码（{code}）{description}"


def _error(response: httpx.Response) -> tuple[str, str]:
    try:
        body = response.json()
        return str(body.get("error", "")), str(body.get("error_description", ""))[:200]
    except ValueError:
        return "", ""


def _tokens(body: dict, now: float) -> Tokens:
    try:
        return Tokens(body["access_token"], body["refresh_token"], now + int(body.get("expires_in", 3600)) - 60)
    except (KeyError, ValueError) as exc:
        raise RemoteStoreError("微软返回的登录信息不完整") from exc


def start_device_flow(
    client_id: str, *, scope: str = SCOPE, transport: httpx.BaseTransport | None = None,
) -> DeviceFlow:
    """`scope` 默认是 OneDrive 的；发 Outlook 邮件传 `adapters.delivery.graph_mail.SCOPE`。"""
    response = _post(f"{AUTHORITY}/devicecode", {"client_id": client_id, "scope": scope}, transport)
    if response.status_code != 200:
        code, description = _error(response)
        raise RemoteStoreError(_explain_start_failure(code, description))
    body = response.json()
    return DeviceFlow(
        body["device_code"], body["user_code"], body.get("verification_uri", "https://microsoft.com/devicelogin"),
        time.time() + int(body.get("expires_in", 900)), int(body.get("interval", 5)))


def poll_device_flow(
    client_id: str, flow: DeviceFlow, *, label: str = "OneDrive", transport: httpx.BaseTransport | None = None,
) -> Tokens | Pending:
    """问一次：用户点完了返回令牌，还没点完返回 `Pending`；过期/拒绝/出错抛异常。"""
    if time.time() >= flow.expires_at:
        raise RemoteAuthError(f"登录码过期了，请重新点「连接 {label}」")
    now = time.time()
    response = _post(f"{AUTHORITY}/token", {
        "client_id": client_id, "grant_type": _DEVICE_GRANT, "device_code": flow.device_code}, transport)
    if response.status_code == 200:
        return _tokens(response.json(), now)
    code, description = _error(response)
    if code == "authorization_pending":
        return Pending()
    if code == "slow_down":
        return Pending(slow_down=True)
    if code in ("authorization_declined", "access_denied"):
        raise RemoteAuthError("你在微软页面上拒绝了授权")
    if code in ("expired_token", "bad_verification_code"):
        raise RemoteAuthError(f"登录码过期了，请重新点「连接 {label}」")
    if code in ("invalid_client", "unauthorized_client"):
        raise RemoteStoreError(f"应用 ID 不对，或应用没开「允许公共客户端流」（{code}）{description}")
    raise RemoteStoreError(f"登录失败（{code}）{description}")


def refresh_tokens(
    client_id: str, refresh_token: str, *, scope: str = SCOPE, label: str = "OneDrive",
    transport: httpx.BaseTransport | None = None,
) -> Tokens:
    now = time.time()
    response = _post(f"{AUTHORITY}/token", {
        "client_id": client_id, "grant_type": "refresh_token", "refresh_token": refresh_token,
        "scope": scope}, transport)
    if response.status_code == 200:
        return _tokens(response.json(), now)
    code, description = _error(response)
    if code == "invalid_grant":
        raise RemoteAuthError(f"{label} 的授权已失效或被撤销，请到设置里重新连接")
    if response.status_code >= 500:
        raise RemoteUnavailable(f"微软登录服务暂时不可用（{response.status_code}）")
    raise RemoteStoreError(f"续期失败（{code}）{description}")


# ── 跳转登录（授权码 + PKCE） ─────────────────────────────────────────

def new_pkce() -> tuple[str, str]:
    """(verifier, challenge)：verifier 只留在服务器，challenge 给微软；换令牌时微软核对两者对得上。"""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def authorize_url(client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    query = urlencode({
        "client_id": client_id, "response_type": "code", "redirect_uri": redirect_uri, "response_mode": "query",
        "scope": SCOPE, "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        "prompt": "select_account"})
    return f"{AUTHORITY}/authorize?{query}"


def exchange_code(
    client_id: str, code: str, redirect_uri: str, verifier: str, *, transport: httpx.BaseTransport | None = None,
) -> Tokens:
    now = time.time()
    response = _post(f"{AUTHORITY}/token", {
        "client_id": client_id, "grant_type": "authorization_code", "code": code,
        "redirect_uri": redirect_uri, "code_verifier": verifier, "scope": SCOPE}, transport)
    if response.status_code == 200:
        return _tokens(response.json(), now)
    error, description = _error(response)
    if "AADSTS50059" in description or "AADSTS50194" in description or "AADSTS70011" in description:
        raise RemoteStoreError(f"{_SINGLE_TENANT_HINT}（{error}）")
    if "AADSTS50011" in description or "AADSTS500113" in description:
        raise RemoteStoreError(
            f"微软应用里没有登记这个回调地址：{redirect_uri}。到 Entra 管理中心 → 应用注册 → 身份验证，"
            "在「移动和桌面应用程序」下添加它；也可以改用验证码方式连接")
    if error == "invalid_grant":
        raise RemoteAuthError("这次授权已失效（可能页面停太久，或重复提交了），请重新连接")
    if response.status_code >= 500:
        raise RemoteUnavailable(f"微软登录服务暂时不可用（{response.status_code}）")
    raise RemoteStoreError(f"登录失败（{error}）{description}")
