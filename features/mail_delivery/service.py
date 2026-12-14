"""features/mail_delivery：发信配置的管理 + 发信。

组合 `domain/connections`（配置和加密凭据都存在那张表上，`kind="smtp"`）
+ `caps/secrets`（派生解密密钥）+ `caps/probe`（强制 adapter 的 check()
结果形状）+ `adapters/delivery/smtp`。本模块不开表。

★ **2026-10-23：从「一个账号恰好一条」放宽成「多条、一条生效」**（用户：
「邮件发送也是一样，都按照一个逻辑」）。这里原来写着一条明确反对多条的理由：
「一个账号只留一条——『同时配两个发信服务器』不是这个产品要解决的问题，多一条
只会让『用哪个发』变成又一个要问的问题」。

那条顾虑**有答案，而且答案是现成的**：`active_mail_profile()` 用的规则和
`features/fulltext.active_proxy`、`features/{metadata_lookup,discovery}` 挑数据源
凭据的那份一字不差——**在启用着的里面挑 `is_default`，没设过默认就用第一条启用
的**。所以「用哪个发」不是又一个要问的问题，它有一个定好的答案，而卡片上那个
★ 就是这个答案的显示。记在这儿是因为那条理由当时是认真写下来的，被推翻了就该
留下为什么，而不是悄悄删掉。

**为什么单独一个 feature 而不是塞进 `features/connection_setup`**：那个模块
自己的 docstring 写着它只管 `source_credential` 一种 kind，「怎么管理某一种
kind 是各 feature 自己的业务知识」。SMTP 的管理动作和数据源凭据不一样（它有
发件人、加密方式、「连一次试试」），塞进去会变成按 kind 分支的 switch。

**为什么它不认识「分享」这件事**：features 之间禁止互相 import（lint 规则 4）。
所以本模块只提供「把这段文字发给这些人」，而「信里写什么」由 app 层
（`app/pages/library/routes_share.py`）决定——那本来就是用户可见的文案，
属于页面层。

`_secret_key()` / `derive_key(..., purpose="connections")` 这个约定是和
`features/{ai_enrichment,connection_setup}` **刻意重复的一份**，理由同上。
三处必须手动保持同步。
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence

from adapters.delivery import graph_mail
from adapters.delivery.smtp import SECURITY_MODES, SmtpError
from adapters.delivery.smtp import check as _smtp_check
from adapters.delivery.smtp import send as _smtp_send
from adapters.remote import ms_oauth
from caps.probe import ProbeResult, fail, run_check
from caps.remotestore import RemoteStoreError
from caps.secrets import derive_key
from domain.connections import (
    ConnectionDTO,
    ConnectionNotFound,
    clear_secret,
    create_connection,
    delete_connection,
    get_connection,
    get_decrypted_secret,
    list_connections,
    record_check_result,
    rotate_secret,
    set_default_connection,
    update_connection,
)
from infra.config import settings
from infra.errors import AppError

#: 这个 feature 管哪一种 kind。名字里带 MAIL 是为了和
#: `features/fulltext.PROXY_CONNECTION_KIND` 对称——一个裸 `KIND` 作为跨模块
#: 的导出名说不清自己是谁的。
MAIL_CONNECTION_KIND = "smtp"

#: 两种「没法发信」，**刻意分开报**（和 §37.6 把「一个模板都没建」和「建了但
#: 一个都没勾中」分开同一条理由）：它们要用户做的事不一样，合成一句的话其中
#: 一半的人会被指去做一件他已经做过的事。
NO_MAIL_PROFILE_ERROR = "还没有配置 SMTP 发信服务器——去设置页的「邮件发送」里加一条"
NO_ACTIVE_MAIL_PROFILE_ERROR = (
    "配了 SMTP，但没有一条生效的——去设置页的「邮件发送」里启用一条，或者点「设为生效」"
)

_CONNECTIONS_SECRET_PURPOSE = "connections"


class MailNotConfigured(AppError):
    """发不出信：一条都没配，或者配了但没有一条生效的。

    两种情况用的是**同一个异常类、不同的消息**——调用方
    （`app/pages/library/routes_share.py`）对它们的处置完全一样（把这句话放进
    `mail_error` 给用户看），而用户要做的事全在那句话里。为此多一个异常类只会
    让每个 `except` 都写两遍。
    """

    status_code = 400
    code = "mail_not_configured"


def _secret_key() -> str:
    cfg = settings()
    return derive_key(cfg.app_secret_key, salt=cfg.app_secret_salt, purpose=_CONNECTIONS_SECRET_PURPOSE)


# ── 配置的管理（设置页那张卡片）────────────────────────────────────────────


def list_mail_profiles(db, account_id: int) -> list[ConnectionDTO]:
    """这个账号配过的所有发信配置（**含停用的**）。

    设置页那张卡片要全列出来——它是唯一能把一条再启用回来的地方，滤掉停用的
    等于让停用悄悄变成不可逆（§48.1 给标签立的同一条）。
    """
    return list_connections(db, account_id=account_id, kind=MAIL_CONNECTION_KIND)


def mail_host_of(profile: ConnectionDTO | None) -> str:
    """一条配置里的服务器地址。`config` 是自由 dict，所以这里兜一下类型。"""
    if profile is None:
        return ""
    raw = profile.config.get("host") if isinstance(profile.config, dict) else None
    return raw.strip() if isinstance(raw, str) else ""


def mail_config_of(profile: ConnectionDTO | None) -> dict:
    """一条配置里那五项，规范化成页面能直接用的形状。

    只在这一处兜类型和兜默认值：页面、编辑面板和测试读的都是它，三份各自
    `config.get(...)` 必然漂。**密码不在里面**——见 `mail_profile_context`
    那一段。
    """
    cfg = profile.config if (profile is not None and isinstance(profile.config, dict)) else {}
    username = str(cfg.get("username") or "")
    return {
        "host": str(cfg.get("host") or ""),
        "port": cfg.get("port") or "",
        "username": username,
        "from_addr": str(cfg.get("from_addr") or "") or username,
        "security": str(cfg.get("security") or "starttls"),
        "provider": str(cfg.get("provider") or "smtp"),
        "connected": cfg.get("connected") is not False,
    }


def active_mail_profile(db, account_id: int) -> ConnectionDTO | None:
    """发信此刻真正会用的那条，没有就是 None。

    规则：**在启用着的里面挑 `is_default`，没设过默认就用第一条启用的。**
    和 `features/fulltext.active_proxy` / 那两个 feature 挑数据源凭据的那份
    一字不差。

    那个兜底不是可有可无的：只配了一条的人，不该因为没点过「设为生效」就发现
    信发不出去——而「悄悄发不出去」正是这条路上最难查的那种故障（页面上一切
    正常，只是分享的时候提示发信失败，理由还写的是别的）。

    **没填主机的那条不算候选**（Outlook 例外：它没有主机，登录成功了才算）：它发不出任何信，所以它不能是「生效的那条」。
    2026-10-23 之前主机不是必填的，所以老数据里可能有这种半截配置；新存的
    一律过 `_clean_mail_fields`，进不来。
    """
    candidates = [
        row for row in list_mail_profiles(db, account_id)
        if row.enabled and (mail_host_of(row) or (is_outlook(row) and row.config.get("connected") is True))
    ]
    defaults = [row for row in candidates if row.is_default]
    rows = defaults or candidates
    return rows[0] if rows else None


def is_configured(db, account_id: int) -> bool:
    """能不能发信。

    **签名和含义都没变**，变的只是它从哪儿读：2026-10-23 之前是「那一条
    SMTP 配置启用着而且填了主机」，现在是「有一条生效的」。
    `app/pages/library/context.py` 和设置页那两个调用方因此一行都不用改。
    """
    return active_mail_profile(db, account_id) is not None


def _clean_mail_fields(
    *, host: str, port: int | None, username: str, from_addr: str, security: str
) -> dict:
    """存之前的校验和归一化。

    **只有主机是必填的。** 没有主机这条配置发不出任何信，而「保存成功了但发
    不出去」是最难查的那种故障。用户名可以空（有些内网中继不要认证），端口
    可以空（adapter 按加密方式挑默认端口）。

    **发件人留空就用用户名**：几乎所有服务商都要求两者一致（Gmail/Outlook
    不一致直接拒信），所以「没填」的正确含义是「和登录账号一样」，不是「空」。

    **这里不校验发件人长什么样**——那是 `adapters/delivery/smtp` 的事：它的
    `check()` 会校验，而且它拒绝换行是为了挡响应头/邮件头注入，这种判定**一处
    就够**（§33.3 那一轮正是因为 `check()` 不看邮件头，才出现「测一下说通了、
    真发信才炸」）。
    """
    value = (host or "").strip()
    if not value:
        raise AppError("发信服务器地址不能为空")
    mode = (security or "starttls").strip().lower()
    if mode not in SECURITY_MODES:
        raise AppError(f"加密方式必须是 {list(SECURITY_MODES)} 之一")
    clean_username = (username or "").strip()
    return {
        "host": value,
        "port": int(port) if port else None,
        "username": clean_username,
        "from_addr": (from_addr or "").strip() or clean_username,
        "security": mode,
    }


def _own_mail_profile(db, *, account_id: int, profile_id: int) -> ConnectionDTO:
    """这条配置是不是这个账号的。不是就当它不存在——**不区分「没有」和「不是
    你的」**（和 `app/pages/library._require_library` 同一套）。"""
    profile = get_connection(db, profile_id)
    if profile.account_id != account_id or profile.kind != MAIL_CONNECTION_KIND:
        raise ConnectionNotFound(f"这个账号下没有 id={profile_id} 的发信配置")
    return profile


def add_mail_profile(
    db,
    *,
    account_id: int,
    name: str = "",
    host: str,
    port: int | None = None,
    username: str = "",
    from_addr: str = "",
    security: str = "starttls",
    password: str | None = None,
) -> ConnectionDTO:
    """加一条发信配置。名字留空就用主机名兜底。

    **这个账号的第一条自动设成生效的那条。** 否则绝大多数人（只配一个邮箱）
    加完会发现信发不出去，而页面上看不出是少做了「设为生效」这一步。

    （下面这些函数里的 `db.commit()` 不是必需的——请求级的那个 session 成功
    时自己会 commit，见 `app/shell/deps.db`。写出来是为了和
    `features/fulltext` 那几个兄弟函数一致，也让脚本里直接调它时行为一样。）
    """
    config = _clean_mail_fields(
        host=host, port=port, username=username, from_addr=from_addr, security=security
    )
    label = (name or "").strip() or config["host"]
    first = not list_mail_profiles(db, account_id)
    profile = create_connection(
        db,
        account_id=account_id,
        kind=MAIL_CONNECTION_KIND,
        name=label,
        config=config,
        secret_plain=password or None,
        secret_key=_secret_key() if password else None,
        is_default=first,
    )
    db.commit()
    return profile


def update_mail_profile(
    db,
    *,
    account_id: int,
    profile_id: int,
    host: str,
    port: int | None,
    username: str,
    from_addr: str,
    security: str,
    name: str = "",
    password: str | None = None,
) -> ConnectionDTO:
    """改这一条的名字和那五个字段。

    ★ **那五个 config 字段全是必填的，一个默认值都不给**——这个函数是对它们
    的**整体替换**（编辑面板一次提交全部五个）。给它们留 `""` / `None` 默认值
    的话，调用方漏传一个就把那个字段**悄悄清空了**：我自己的测试第一次就撞上
    这个（只改端口，结果用户名和发件人一起没了，然后发信在 adapter 那层报
    「邮件地址不能为空」——一个和真因完全不沾边的错误）。

    漏传现在是 `TypeError`，响亮地失败。和 §49 把启停的 `enabled` 改成必填
    是同一条道理：**"漏传"和"要清空"必须长得不一样。**

    `name` 和 `password` 可以不传，因为它们的"不传"有**明确定义的含义**
    （见下面两段），不是"清空"。`add_mail_profile` 那边仍然留着默认值——
    新建的时候没有旧值可丢，`username=""` 就是字面意思。

    ★ **`password=None` 表示不动已经存着的那个。** 设置页那个框永远是空的
    （我们永远不会把密码回填到页面上），把空串当「清空密码」会让用户每改一次
    端口就把密码弄丢——而且一点提示都没有。要清掉密码得**明确**传空字符串
    （有些内网中继不要认证）。和 AI 连接那张卡片的 `api_key` 同一条规矩
    （§42.3①）。

    **`enabled` / `is_default` 不在这儿改**——它们各有自己的按钮。混进这个
    部分更新里的话，用户只改了个端口就会悄悄把它停用掉、或者从生效上摘下来
    （§42.3② 踩过的同款，§49 又在四个按钮上栽了一次）。
    """
    profile = _own_mail_profile(db, account_id=account_id, profile_id=profile_id)
    config = _clean_mail_fields(
        host=host, port=port, username=username, from_addr=from_addr, security=security
    )
    label = (name or "").strip() or profile.name
    updated = update_connection(db, profile.id, name=label, config=config)
    if password is not None:
        # 空字符串 = 明确要求清掉密码。这两件事在 `domain/connections` 里是
        # 两个函数——`rotate_secret` 的 `secret_plain` 不收 None（它一定要
        # 加密点什么），「没有凭据」是 `clear_secret`（§33.4 踩过一次）。
        if password:
            rotate_secret(db, profile.id, secret_plain=password, secret_key=_secret_key())
        else:
            clear_secret(db, profile.id)
        updated = get_connection(db, profile.id)
    db.commit()
    return updated


def set_mail_profile_enabled(
    db, *, account_id: int, profile_id: int, enabled: bool
) -> ConnectionDTO:
    """启用 / 停用。

    **传目标值，不是「翻一下」**（§39.G2）：这个按钮是从一屏可能已经过期的
    HTML 上点的，翻转的语义依赖「现在是什么状态」，于是两次快点、或者两个
    标签页同时点，结果取决于到达顺序。§49 那一轮四个按钮就是栽在这上面的，
    而且**单次点击看着完全正常**。
    """
    profile = _own_mail_profile(db, account_id=account_id, profile_id=profile_id)
    updated = update_connection(db, profile.id, enabled=bool(enabled))
    db.commit()
    return updated


def set_active_mail_profile(db, *, account_id: int, profile_id: int) -> ConnectionDTO:
    """把这一条设成生效的那条（同一个 kind 下原来那条自动让位）。同样是传目标。"""
    profile = _own_mail_profile(db, account_id=account_id, profile_id=profile_id)
    updated = set_default_connection(db, profile.id)
    db.commit()
    return updated


def delete_mail_profile(db, *, account_id: int, profile_id: int) -> str:
    """删掉一条，返回它的名字给提示文案用。

    删掉生效的那条之后 `active_mail_profile()` 会自己退到别的启用着的那条——
    所以这里不需要再挑一条补上，也**不该**替用户挑（他可能就是想暂时发不出信）。

    ★ **不拦**（§10.4 可撤销的不拦），但这一条是四张卡片里最接近边界的：删掉
    之后库里那个应用密码就没了，而应用密码在 Gmail/Outlook 那边**只显示一次**，
    所以重新配要去服务商那边再生成一个。考虑过给它一个确认框，没加，两个理由：
    ① 另外两张同样存着凭据的卡片（AI 连接、数据源凭据）都不拦，单独给这一张
    加一道闸只会让「什么时候要确认」变得没规律；② 真正不可撤销的是「数据没了」
    （删一个标签会把它和 40 篇文献的关联一起带走，那张卡片因此要勾确认），而
    这里丢的是一个**用户自己随时能再生成**的凭据。代价写在按钮的 `title` 上，
    让他在按之前就看见。
    """
    profile = _own_mail_profile(db, account_id=account_id, profile_id=profile_id)
    delete_connection(db, profile.id)
    db.commit()
    return profile.name


def check_mail_profile(db, *, account_id: int, profile_id: int, transport=None) -> ProbeResult:
    """连一次、登一次、校验发件人，**不发信**，并把结果落在这一行上。

    ★ **这个「测一下」是按行给的**，和机构代理那张卡片不一样。那边的偏离理由
    （§52.6）在这里不成立：代理的探针要走扩展那条**账号级**的命令循环（代理
    会话在用户自己的浏览器里，服务端一个字节都没有），而 trace 的 `source_url`
    是脱敏存的，**没有任何载体能表达「刚才测的是哪一行」**。SMTP 凭据本来就在
    服务端，所以这一条服务端自己就能做，也就能按行做。

    显示结果时**要连时间一起显示**——这是上一次测试的结论，不是此刻的真相
    （应用密码会被吊销，服务商也会改策略）。

    **不发信是刻意的**：一次「测一下」往别人收件箱扔一封信是副作用。代价是它
    测不出「信能不能到达对方收件箱」——那件事只有真发一次才知道（§33.10-3）。
    """
    profile = _own_mail_profile(db, account_id=account_id, profile_id=profile_id)
    if is_outlook(profile):
        result = _outlook_check(db, profile, transport=transport)
        record_check_result(db, profile.id, ok=result.ok, message=result.message)
        db.commit()
        return result
    password = (
        get_decrypted_secret(db, profile.id, secret_key=_secret_key()) if profile.has_secret else None
    )
    result = run_check(
        lambda config: _smtp_check(config, password=password, transport=transport), profile.config
    )
    record_check_result(db, profile.id, ok=result.ok, message=result.message)
    db.commit()
    return result


# ── 发信 ──────────────────────────────────────────────────────────────────

#: 收件人输入框里认的分隔符。逗号、分号、空白都算——人粘贴一串地址时
#: 用哪个全凭习惯，而「你分隔符用错了」不是一个值得报给用户的错误。
_RECIPIENT_SEPARATORS = ",;\r\n\t "


def parse_recipients(raw: str) -> list[str]:
    """把收件人输入框里那一行文字拆成地址列表，顺序去重。

    **不校验地址长什么样**——那是 `adapters/delivery/smtp` 的事（它拒绝
    换行是为了挡 header injection，一处判定就够了）。这里只负责「用户打的
    这一串里有几个地址」。
    """
    buffer = raw or ""
    for sep in _RECIPIENT_SEPARATORS:
        buffer = buffer.replace(sep, ",")
    seen: list[str] = []
    for part in buffer.split(","):
        address = part.strip()
        if address and address not in seen:
            seen.append(address)
    return seen


def _active_for_send(db, account_id: int) -> tuple[ConnectionDTO, str | None]:
    """发信要用的那条 + 解出来的密码。

    两种「没法发信」**报不同的话**（见 `NO_MAIL_PROFILE_ERROR` 上面那段）：
    一条都没配 → 去加一条；配了但没有生效的 → 去启用一条。判据就是「这个
    账号有没有行」。
    """
    profile = active_mail_profile(db, account_id)
    if profile is None:
        rows = list_mail_profiles(db, account_id)
        if any(is_outlook(row) and row.enabled and row.config.get("connected") is False for row in rows):
            raise MailNotConfigured(OUTLOOK_NOT_CONNECTED)
        has_any = bool(rows)
        raise MailNotConfigured(NO_ACTIVE_MAIL_PROFILE_ERROR if has_any else NO_MAIL_PROFILE_ERROR)
    if is_outlook(profile):
        return profile, None            # Outlook 的凭据是令牌（JSON），不是密码
    password = (
        get_decrypted_secret(db, profile.id, secret_key=_secret_key()) if profile.has_secret else None
    )
    return profile, password


def send_mail(
    db,
    *,
    account_id: int,
    to_addrs: Sequence[str],
    subject: str,
    body: str,
    transport=None,
) -> None:
    """用**生效的那条**配置发一封纯文本信。

    **签名一个字都没变**（2026-10-23 从「那一条」改成「生效的那条」），所以
    `app/pages/library/routes_share.py` 那个调用点不用动。

    没有可用的配置抛 `MailNotConfigured`，发失败抛 `SmtpError`。

    **同步发**，和这个项目里其它对外 I/O 一样（没有后台 worker，见
    `features/fulltext` §10.2 的同一段说明）。所以 adapter 那边的超时不是
    优化：它决定了用户的浏览器最多转多久。
    """
    profile, password = _active_for_send(db, account_id)
    if is_outlook(profile):
        _outlook_send(db, profile, to_addrs=to_addrs, subject=subject, body=body, transport=transport)
        return
    _smtp_send(
        profile.config,
        password=password,
        to_addrs=to_addrs,
        subject=subject,
        body=body,
        transport=transport,
    )


# ── Outlook / Microsoft 365（OAuth，Graph 发信）──────────────────────────────
#
# 微软 365 默认关了 SMTP 密码认证，所以这一类配置不走 SMTP：同样存在 `kind="smtp"` 这张
# 表里，`config["provider"] == "outlook"`，凭据（加密）是 JSON：`{"refresh_token", "flow"}`。
# 登录用和 OneDrive **同一个**微软应用（`ONEDRIVE_CLIENT_ID`）、同一套设备码流程，
# 只是多要一个 `Mail.Send` 权限（应用注册里要先加上）。

OUTLOOK = "outlook"
OUTLOOK_NOT_CONNECTED = "还没有连接 Outlook：到设置页「邮件发送」里点「连接」"

#: 测试用：不为 None 时，Outlook 的联网（微软登录 + Graph）都走这个传输
transport_override = None


def is_outlook(profile: ConnectionDTO | None) -> bool:
    return profile is not None and isinstance(profile.config, dict) and profile.config.get("provider") == OUTLOOK


def _outlook_client_id(profile: ConnectionDTO) -> str:
    return str(profile.config.get("client_id") or settings().onedrive_client_id or "")


def _outlook_data(db, profile_id: int) -> dict:
    raw = get_decrypted_secret(db, profile_id, secret_key=_secret_key())
    return json.loads(raw) if raw else {}


def _outlook_save(db, profile_id: int, data: dict) -> None:
    rotate_secret(db, profile_id, secret_plain=json.dumps(data), secret_key=_secret_key())


def add_outlook_profile(db, *, account_id: int, name: str = "") -> ConnectionDTO:
    """加一条「Outlook」配置（还没登录：`connected=False`）。第一条自动设成生效。"""
    first = not list_mail_profiles(db, account_id)
    profile = create_connection(
        db, account_id=account_id, kind=MAIL_CONNECTION_KIND, name=(name or "").strip() or "Outlook",
        config={"provider": OUTLOOK, "connected": False, "from_addr": ""},
        secret_plain="{}", secret_key=_secret_key(), is_default=first,
    )
    db.commit()
    return profile


def outlook_start(db, *, account_id: int, profile_id: int, transport=None) -> dict:
    """开始设备码授权：向微软要一个临时码，存下来（加密），返回给页面显示的内容。"""
    profile = _own_mail_profile(db, account_id=account_id, profile_id=profile_id)
    if not is_outlook(profile):
        raise SmtpError("这条配置不是 Outlook")
    client_id = _outlook_client_id(profile)
    if not client_id:
        raise SmtpError("服务器还没配置微软应用 ID（ONEDRIVE_CLIENT_ID），联系管理员")
    try:
        flow = ms_oauth.start_device_flow(
            client_id, scope=graph_mail.SCOPE, transport=transport or transport_override)
    except RemoteStoreError as exc:
        raise SmtpError(str(exc)) from exc
    data = _outlook_data(db, profile.id)
    data["flow"] = {"device_code": flow.device_code, "user_code": flow.user_code,
                    "verification_uri": flow.verification_uri, "expires_at": flow.expires_at,
                    "interval": flow.interval}
    _outlook_save(db, profile.id, data)
    db.commit()
    return {"user_code": flow.user_code, "verification_uri": flow.verification_uri,
            "expires_at": flow.expires_at, "interval": flow.interval}


def outlook_pending(db, *, account_id: int, profile_id: int) -> dict | None:
    """正在等用户在微软页面上点同意的那次授权（页面刷新后还能接着显示）；没有或已过期返回 None。"""
    profile = _own_mail_profile(db, account_id=account_id, profile_id=profile_id)
    if not is_outlook(profile):
        return None
    flow = _outlook_data(db, profile.id).get("flow")
    if not flow or time.time() >= flow["expires_at"]:
        return None
    return {k: flow[k] for k in ("user_code", "verification_uri", "expires_at", "interval")}


def outlook_poll(db, *, account_id: int, profile_id: int, transport=None) -> str:
    """问微软一次。`"pending"`（还没点完）或 `"connected"`（已保存令牌、读出了邮箱）。
    码过期、被拒绝、权限不对等抛 `SmtpError`。"""
    profile = _own_mail_profile(db, account_id=account_id, profile_id=profile_id)
    transport = transport or transport_override
    data = _outlook_data(db, profile.id)
    flow_data = data.get("flow")
    if not flow_data:
        raise SmtpError("没有正在进行的授权，请重新点「连接」")
    flow = ms_oauth.DeviceFlow(flow_data["device_code"], flow_data["user_code"], flow_data["verification_uri"],
                               flow_data["expires_at"], flow_data["interval"])
    try:
        result = ms_oauth.poll_device_flow(_outlook_client_id(profile), flow, label="Outlook", transport=transport)
    except RemoteStoreError as exc:
        if "过期" in str(exc) or "拒绝" in str(exc):
            data.pop("flow", None)
            _outlook_save(db, profile.id, data)
            db.commit()
        raise SmtpError(str(exc)) from exc
    if isinstance(result, ms_oauth.Pending):
        return "pending"
    data.pop("flow", None)
    data["refresh_token"] = result.refresh_token
    _outlook_save(db, profile.id, data)
    try:
        address = graph_mail.whoami(result.access_token, transport=transport)
    except SmtpError as exc:
        update_connection(db, profile.id, config={**profile.config, "connected": True})
        record_check_result(db, profile.id, ok=False, message=str(exc))
        db.commit()
        return "connected"
    update_connection(db, profile.id, config={**profile.config, "connected": True, "from_addr": address})
    record_check_result(db, profile.id, ok=True, message=f"Outlook 连接正常（{address}）")
    db.commit()
    return "connected"


def _outlook_token(db, profile: ConnectionDTO, *, transport=None) -> str:
    """用刷新令牌换一个新的 access token，**并把微软可能换发的新刷新令牌存回去**。"""
    data = _outlook_data(db, profile.id)
    if not data.get("refresh_token") or profile.config.get("connected") is False:
        raise SmtpError(OUTLOOK_NOT_CONNECTED)
    try:
        tokens = ms_oauth.refresh_tokens(
            _outlook_client_id(profile), data["refresh_token"], scope=graph_mail.SCOPE, label="Outlook",
            transport=transport or transport_override)
    except RemoteStoreError as exc:
        raise SmtpError(str(exc)) from exc
    if tokens.refresh_token != data["refresh_token"]:
        _outlook_save(db, profile.id, {**data, "refresh_token": tokens.refresh_token})
        db.commit()
    return tokens.access_token


def _outlook_send(db, profile, *, to_addrs, subject, body, transport=None) -> None:
    token = _outlook_token(db, profile, transport=transport)
    graph_mail.send(token, to_addrs=to_addrs, subject=subject, body=body,
                    transport=transport or transport_override)


def _outlook_check(db, profile, *, transport=None) -> ProbeResult:
    try:
        token = _outlook_token(db, profile, transport=transport)
    except SmtpError as exc:
        return fail(str(exc))
    return graph_mail.check(token, transport=transport or transport_override)


__all__ = [
    "MAIL_CONNECTION_KIND",
    "NO_ACTIVE_MAIL_PROFILE_ERROR",
    "NO_MAIL_PROFILE_ERROR",
    "OUTLOOK",
    "SECURITY_MODES",
    "MailNotConfigured",
    "SmtpError",
    "active_mail_profile",
    "add_mail_profile",
    "add_outlook_profile",
    "check_mail_profile",
    "delete_mail_profile",
    "is_configured",
    "is_outlook",
    "list_mail_profiles",
    "mail_config_of",
    "mail_host_of",
    "outlook_poll",
    "outlook_pending",
    "outlook_start",
    "parse_recipients",
    "send_mail",
    "set_active_mail_profile",
    "set_mail_profile_enabled",
    "update_mail_profile",
]
