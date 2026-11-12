"""SMTP 发信适配器。

**这个目录在 2026-10-18（§27.1）被删过一次**，理由是"零引用的可用能力不是
能力，是负债"。现在它以**有真消费者**的身份回来：分享面板要把那条链接用
邮件发出去（`features/mail_delivery`）。回来的不是原来那份代码——原来那个
是为"推送摘要"写的，形状和需求都不一样。

和所有 adapter 一样：**不 import 任何 domain/features**（lint 规则 2），
只认"一份配置 + 一段文本"，连接信息从哪来、密码怎么解密都不是它的知识。

`check()` 满足 `caps.probe.CheckFn` 协议，和
`adapters/sources/crossref.check` 是同一个形状。
"""

from __future__ import annotations

import smtplib
import ssl
from collections.abc import Mapping, Sequence
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from typing import Any

from caps.probe import ProbeResult, fail, ok

#: 一封信最多多少个收件人。
#:
#: 不是技术限制，是**别让这个功能变成群发工具**：分享一条链接给几个同事是
#: 正常用法，一次塞两百个地址不是。真有群发需求的人应该用邮件客户端。
MAX_RECIPIENTS = 20

#: 连接和发信的超时（秒）。SMTP 握手卡住是很常见的（端口被墙、TLS 不匹配），
#: 而发信是在请求里同步做的——没有超时就是让用户的浏览器一直转圈。
TIMEOUT_SECONDS = 15

#: `security` 的三种取值。`starttls` 是绝大多数服务商（Gmail 587 / 学校
#: 邮件网关）的形态，所以是默认值。
SECURITY_MODES = ("starttls", "ssl", "none")


class SmtpError(RuntimeError):
    """发信失败。消息是给人看的，**不包含密码**。"""


def _clean_address(value: str) -> str:
    """校验一个邮件地址，接受 `a@b.c` 和 `显示名 <a@b.c>` 两种写法。

    **先拒绝换行，再 parseaddr**，顺序不能反：收件人和主题最终会进邮件头，
    而邮件头是按行分隔的——一个带 `\\r\\n` 的地址可以往信里插任意的头
    （抄送、甚至另起一封信），这就是 header injection。`parseaddr` 自己
    不管这件事，先把换行挡在外面才安全。

    为什么要认显示名：设置页那个框叫「发件人」，人很自然会写名字
    （实测有人填了 `Rui Chen`）。只认裸地址的话，要么拒掉一个合理的输入，
    要么像之前那样让「测一下」说通了、真发信才报错。
    """
    raw = (value or "").strip()
    if not raw:
        raise SmtpError("邮件地址不能为空")
    if any(ch in raw for ch in "\r\n"):
        raise SmtpError("邮件地址里不能有换行")
    display_name, address = parseaddr(raw)
    if "@" not in address or address.startswith("@") or address.endswith("@"):
        raise SmtpError(f"这不像一个邮件地址：{raw}")
    # `formataddr` 负责在显示名里有逗号/引号时加引号转义——自己拼字符串
    # 会在 `张三, 李四 <a@b.c>` 这种名字上把一个地址拆成两个。
    return formataddr((display_name, address)) if display_name else address


def address_only(value: str) -> str:
    """只要地址那一半（`显示名 <a@b.c>` → `a@b.c`）。

    SMTP 的信封收件人（`RCPT TO`）要的是裸地址，而 `To:` 头可以带显示名。
    这两个是不同的东西，`smtplib.send_message` 自己会从头里取信封地址，
    所以这个函数现在只给校验用——但它是"显示名只属于邮件头"这件事的
    唯一出口，要用的时候别再写第二份。
    """
    return parseaddr(value or "")[1]


def _clean_subject(value: str) -> str:
    """主题同理：换行一律压成空格，不是拒绝——主题里不小心粘进一个换行
    很常见，而把它压掉不会损失用户的意思。"""
    return " ".join((value or "").split()) or "(无主题)"


def build_message(
    *, from_addr: str, to_addrs: Sequence[str], subject: str, body: str
) -> EmailMessage:
    """拼一封纯文本信。单独抽出来是因为它是纯函数，可以不开 SMTP 连接就测。"""
    recipients = [_clean_address(a) for a in to_addrs]
    if not recipients:
        raise SmtpError("没有收件人")
    if len(recipients) > MAX_RECIPIENTS:
        raise SmtpError(f"一封信最多 {MAX_RECIPIENTS} 个收件人，这次有 {len(recipients)} 个")

    message = EmailMessage()
    message["From"] = _clean_address(from_addr)
    message["To"] = ", ".join(recipients)
    message["Subject"] = _clean_subject(subject)
    message.set_content(body)
    return message


def _open(config: Mapping[str, Any], *, transport=None):
    """建连接。`transport` 是测试钩子：给了就直接用它，生产路径不传。"""
    host = (config.get("host") or "").strip()
    if not host:
        raise SmtpError("没有配置 SMTP 主机")
    port = int(config.get("port") or 0)
    security = (config.get("security") or "starttls").lower()
    if security not in SECURITY_MODES:
        raise SmtpError(f"security 必须是 {list(SECURITY_MODES)} 之一，收到 {security!r}")
    if not port:
        port = {"ssl": 465, "starttls": 587, "none": 25}[security]

    if transport is not None:
        return transport(host, port, security)
    if security == "ssl":
        return smtplib.SMTP_SSL(host, port, timeout=TIMEOUT_SECONDS, context=ssl.create_default_context())
    return smtplib.SMTP(host, port, timeout=TIMEOUT_SECONDS)


def send(
    config: Mapping[str, Any],
    *,
    password: str | None,
    to_addrs: Sequence[str],
    subject: str,
    body: str,
    transport=None,
) -> None:
    """发一封信。失败一律抛 `SmtpError`，消息里**不带密码**。

    `config`：`host` / `port` / `username` / `from_addr` / `security`。
    `password` 由调用方解密后传进来——这个模块不认识 `domain/connections`，
    也不认识 `caps/secrets`。
    """
    message = build_message(
        from_addr=config.get("from_addr") or config.get("username") or "",
        to_addrs=to_addrs,
        subject=subject,
        body=body,
    )
    security = (config.get("security") or "starttls").lower()
    username = (config.get("username") or "").strip()

    try:
        with _open(config, transport=transport) as server:
            if security == "starttls":
                server.starttls(context=ssl.create_default_context())
            if username:
                server.login(username, password or "")
            server.send_message(message)
    except SmtpError:
        raise
    except smtplib.SMTPAuthenticationError as exc:
        raise SmtpError(f"SMTP 认证被拒绝（用户名或密码不对）：{exc.smtp_code}") from exc
    except smtplib.SMTPException as exc:
        raise SmtpError(f"SMTP 出错：{type(exc).__name__}: {exc}") from exc
    except OSError as exc:
        # 连不上、超时、TLS 握手失败都落在这里
        raise SmtpError(f"连不上 SMTP 服务器：{type(exc).__name__}: {exc}") from exc


def check(config: Mapping[str, Any] | None, *, password: str | None = None, transport=None) -> ProbeResult:
    """满足 `caps.probe.CheckFn`：连一次、登一次，**不发信**。

    刻意不发测试信：一次"测试连接"往别人的收件箱里扔一封信是副作用，而且
    用户点它多半只是想确认配置对不对。真要发一封测试信是设置页上另一个
    按钮的事（它会明确告诉你要发给谁）。

    **但发件人要在这里校验。** 不校验的话这个"通了"是骗人的：连接和登录
    都成功、而真发信在拼邮件头那一步就炸（实测——有人把「发件人」填成了
    `Rui Chen`，测试说通了，发信才报错）。一个说"通了"却发不出去的测试
    比没有测试更坏。
    """
    config = config or {}
    try:
        security = (config.get("security") or "starttls").lower()
        _clean_address(config.get("from_addr") or config.get("username") or "")
        with _open(config, transport=transport) as server:
            if security == "starttls":
                server.starttls(context=ssl.create_default_context())
            username = (config.get("username") or "").strip()
            if username:
                server.login(username, password or "")
        return ok("SMTP 连接正常", host=config.get("host"), security=security)
    except SmtpError as exc:
        return fail(str(exc))
    except smtplib.SMTPAuthenticationError as exc:
        return fail(f"SMTP 认证被拒绝（用户名或密码不对）：{exc.smtp_code}")
    except smtplib.SMTPException as exc:
        return fail(f"SMTP 出错：{type(exc).__name__}: {exc}")
    except OSError as exc:
        return fail(f"连不上 SMTP 服务器：{type(exc).__name__}: {exc}")
