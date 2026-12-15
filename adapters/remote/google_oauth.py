"""Google 账号的「跳转登录」（授权码 + PKCE）和令牌续期，给 Google Drive 用。

和微软的区别：
  - Google 对 Drive 权限不给设备码，只能跳转登录；所以实例必须有 https 的对外网址并在 Google 云控制台登记回调地址。
  - 客户端类型要选「Web 应用」（才能登记 https 回调地址），换令牌时必须带 `client_secret`。密钥只在服务器上用，
    放服务器配置里，不给浏览器。
  - 刷新令牌**不轮换**：续期时 Google 不再返回新的，沿用旧的。只有第一次授权（`prompt=consent`）才会给。
  - 应用在云控制台处于「测试」状态时，刷新令牌 7 天就失效；「发布到生产」后才长期有效。

只请求 `drive.file`：应用只能看到自己创建的文件，不能碰用户的其它文件，也不用经过 Google 的敏感权限审核。

不 import domain/features（lint 规则 2）。异常消息不含令牌和密钥。
"""

from __future__ import annotations

import time
from urllib.parse import urlencode

import httpx

from adapters.remote.ms_oauth import Tokens, new_pkce
from caps.remotestore import RemoteAuthError, RemoteStoreError, RemoteUnavailable

AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/drive.file"
TIMEOUT_SECONDS = 30

__all__ = ["authorize_url", "exchange_code", "new_pkce", "refresh_tokens"]


def authorize_url(client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    query = urlencode({
        "client_id": client_id, "response_type": "code", "redirect_uri": redirect_uri, "scope": SCOPE,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        "access_type": "offline", "prompt": "consent select_account", "include_granted_scopes": "false"})
    return f"{AUTHORIZE}?{query}"


def _post(data: dict[str, str], transport: httpx.BaseTransport | None) -> httpx.Response:
    try:
        with httpx.Client(timeout=TIMEOUT_SECONDS, transport=transport) as client:
            return client.post(TOKEN, data=data)
    except httpx.HTTPError as exc:
        raise RemoteUnavailable(f"连不上 Google 登录服务：{type(exc).__name__}") from exc


def _error(response: httpx.Response) -> tuple[str, str]:
    try:
        body = response.json()
        return str(body.get("error", "")), str(body.get("error_description", ""))[:200]
    except ValueError:
        return "", ""


def _fail(response: httpx.Response, *, refreshing: bool) -> RemoteStoreError:
    error, description = _error(response)
    if error == "invalid_grant":
        if refreshing:
            return RemoteAuthError(
                "Google 的授权已失效或被撤销。如果 Google 云控制台里这个应用还处于「测试」状态，授权 7 天就会失效，"
                "需要把应用发布到生产；请到设置里重新连接")
        return RemoteAuthError("这次授权已失效（可能页面停太久，或重复提交了），请重新连接")
    if error == "redirect_uri_mismatch":
        return RemoteStoreError("Google 应用里没有登记这个回调地址。到 Google 云控制台 → 凭据 → 这个 OAuth 客户端 → "
                                "「已获授权的重定向 URI」添加它")
    if error in ("invalid_client", "unauthorized_client"):
        return RemoteStoreError(f"Google 的客户端 ID 或密钥不对，或客户端类型不是「Web 应用」（{error}）")
    if response.status_code >= 500:
        return RemoteUnavailable(f"Google 登录服务暂时不可用（{response.status_code}）")
    return RemoteStoreError(f"Google 登录失败（{error}）{description}")


def _tokens(body: dict, now: float, refresh_token: str | None) -> Tokens:
    try:
        access = body["access_token"]
        expires = now + int(body.get("expires_in", 3600)) - 60
    except (KeyError, ValueError) as exc:
        raise RemoteStoreError("Google 返回的登录信息不完整") from exc
    refresh = body.get("refresh_token") or refresh_token
    if not refresh:
        raise RemoteStoreError("Google 没有给出长期授权（refresh token）。请到 Google 账号的「第三方应用访问权限」里"
                               "撤销本应用后，重新连接")
    return Tokens(access, refresh, expires)


def exchange_code(
    client_id: str, client_secret: str, code: str, redirect_uri: str, verifier: str, *,
    transport: httpx.BaseTransport | None = None,
) -> Tokens:
    now = time.time()
    response = _post({
        "client_id": client_id, "client_secret": client_secret, "grant_type": "authorization_code",
        "code": code, "redirect_uri": redirect_uri, "code_verifier": verifier}, transport)
    if response.status_code == 200:
        return _tokens(response.json(), now, None)
    raise _fail(response, refreshing=False)


def refresh_tokens(
    client_id: str, client_secret: str, refresh_token: str, *, transport: httpx.BaseTransport | None = None,
) -> Tokens:
    now = time.time()
    response = _post({
        "client_id": client_id, "client_secret": client_secret, "grant_type": "refresh_token",
        "refresh_token": refresh_token}, transport)
    if response.status_code == 200:
        return _tokens(response.json(), now, refresh_token)
    raise _fail(response, refreshing=True)
