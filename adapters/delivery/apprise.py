"""通用推送适配器：Apprise（一条 URL = 一个目的地，Telegram/Discord/企业微信/Slack/邮件/Bark…）。

和 `adapters/delivery/telegram` 同一个形状：**不 import 任何 domain/features**，只认
「一条 Apprise URL + 一段文本」。URL 里带着 token，所以它是**密文**（存在连接的 secret 里），
**任何错误信息、日志都不得包含它**。

只管**发**；收消息（命令机器人）是 `app/bot/channels/` 的事，Apprise 不支持。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import apprise

from caps.probe import ProbeResult, fail, ok

#: 测试注入点：`notify(url, body, title, html) -> bool`。缺省走真 Apprise。
Notify = Callable[[str, str, str | None, bool], bool]


class AppriseError(RuntimeError):
    """发消息失败。消息是给人看的，**不包含 URL（里面有 token）**。"""


def _scheme(url: str) -> str:
    return (url or "").split("://", 1)[0].strip().lower()


def _real_notify(url: str, body: str, title: str | None, html: bool) -> bool:
    client = apprise.Apprise()
    if not client.add(url):
        raise AppriseError("Apprise 不认识这条 URL（检查协议名和格式）")
    return bool(client.notify(
        body=body, title=title or "",
        body_format=apprise.NotifyFormat.HTML if html else apprise.NotifyFormat.TEXT,
    ))


#: 通用「往任意 HTTP 地址 POST」的协议：用户能让服务器去打内网地址（SSRF），一律不收。
#: Telegram/Discord/企业微信这类固定域名的平台才收。
BLOCKED_SCHEMES = frozenset({
    "json", "jsons", "form", "forms", "xml", "xmls", "apprise", "apprises",
    "http", "https", "file", "script",
})


def validate_url(url: str) -> str | None:
    """URL 格式能不能被 Apprise 解析（**不联网、不发消息**）。返回错误说明，None = 合法。"""
    if not (url or "").strip():
        return "没有配置 Apprise URL"
    if "://" not in url:
        return "URL 要形如 `协议://…`，例如 discord://id/token、wecombot://key"
    if _scheme(url) in BLOCKED_SCHEMES:
        return f"出于安全考虑不支持 `{_scheme(url)}://`（可以往任意地址发请求）；请用具体平台的协议"
    if not apprise.Apprise().add(url.strip()):
        return f"Apprise 不认识 `{_scheme(url)}://` 这种 URL，或格式不对"
    return None


def send(
    config: Mapping[str, Any], *, url: str, text: str, title: str | None = None,
    html: bool = False, notify: Notify | None = None,
) -> dict:
    """发一条。`html=True` 表示 `text` 是 HTML（Apprise 会按目标平台转成它认的格式）。
    失败抛 `AppriseError`；`config` 目前没用到，留着和别的适配器同形。"""
    problem = validate_url(url) if notify is None else None
    if problem:
        raise AppriseError(problem)
    try:
        sent = (notify or _real_notify)(url.strip(), text, title, html)
    except AppriseError:
        raise
    except Exception as exc:  # noqa: BLE001 — 第三方库的异常五花八门，统一成不带 URL 的一句话
        raise AppriseError(f"{_scheme(url)} 发送出错：{type(exc).__name__}") from None
    if not sent:
        raise AppriseError(f"{_scheme(url)} 没发出去（token/网络/权限有问题？）")
    return {"ok": True, "service": _scheme(url)}


def check(config: Mapping[str, Any], *, url: str = "") -> ProbeResult:
    """只校验 URL 能被解析，**不发消息**（不同平台没有统一的「只验证凭据」接口，发测试消息会
    打扰用户；真要验证连通性用设置页的「发一条测试」）。"""
    problem = validate_url(url)
    if problem:
        return fail(problem)
    return ok(f"URL 格式有效（{_scheme(url)}）", service=_scheme(url))
