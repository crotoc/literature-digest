"""features/chat_delivery：推送目的地（Telegram 原生 + Apprise 通用）的管理 + 发消息。

2026-12-04 起目的地有两种 kind：`telegram_destination`（原生，支持话题/命令机器人）和
`apprise_destination`（一条 Apprise URL，覆盖 Discord/企业微信/Slack/邮件/Bark…，只能推送）。
管理函数（启停/默认/删除/测试）对两种通用；`config.purposes`（缺省 `["push"]`）决定一条目的地
拿来干什么——命令话题标 `["command"]`，不参与推送。

以下是 Telegram 部分的历史说明：

组合 `domain/connections`（配置和加密凭据都存在那张表上，`kind="telegram_destination"`）
+ `caps/secrets`（派生解密密钥）+ `caps/probe`（强制 adapter 的 check() 结果
形状）+ `adapters/delivery/telegram`。本模块不开表。和 `features/mail_delivery`
是**同一个形状**（挑"生效的那条"的规则字字相同），这不是巧合——两个 feature
都是"给账号选一条生效的外发凭据，再发一段文本"，只是协议不同。

2026-11-17 新增——`telegram_destination` 这个 kind 在 `domain/connections`
里定义了很久（`KINDS` 常量），但从来没有一个 feature 消费它：
`app/pages/settings/page.py` 文件头写着"v1/E2 范围的刻意裁剪：telegram/proxy
两个分区……留给 E4/E5 阶段"，而 E4/E5 实际落地时只做了 `features/mail_delivery`
（邮件），Telegram 这条一直没人捡起来。这次是补这个缺口的**最小版本**：
单一目的地、同步发送，不做 v1 曾经有的"多目的地各自保存 message_id、内容
不变不重发、变了编辑原消息"那套——那套复杂度这次明确不做（见
`refs/browser-extension-v3-revival.md` 的"明确不做"）。
"""

from __future__ import annotations

from adapters.delivery.apprise import AppriseError, Notify, validate_url
from adapters.delivery.apprise import check as _apprise_check
from adapters.delivery.apprise import send as _apprise_send
from adapters.delivery.telegram import (
    TelegramError,
)
from adapters.delivery.telegram import (
    check as _telegram_check,
)
from adapters.delivery.telegram import (
    create_forum_topic as _telegram_create_forum_topic,
)
from adapters.delivery.telegram import (
    delete_forum_topic as _telegram_delete_forum_topic,
)
from adapters.delivery.telegram import (
    send as _telegram_send,
)
from caps.probe import ProbeResult, run_check
from caps.secrets import derive_key
from domain.connections import (
    ConnectionDTO,
    ConnectionNotFound,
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

TELEGRAM_CONNECTION_KIND = "telegram_destination"
APPRISE_CONNECTION_KIND = "apprise_destination"
DESTINATION_KINDS = (TELEGRAM_CONNECTION_KIND, APPRISE_CONNECTION_KIND)
PURPOSE_PUSH = "push"
PURPOSE_COMMAND = "command"

NO_TELEGRAM_DESTINATION_ERROR = "还没有配置 Telegram 目的地——去设置页的「Telegram」里加一条"
NO_ACTIVE_TELEGRAM_DESTINATION_ERROR = (
    "配了 Telegram 目的地，但没有一条生效的——去设置页启用一条，或者点「设为生效」"
)

#: 和 `features/mail_delivery`/`features/ai_enrichment`/`features/connection_setup`
#: 刻意重复的同一份约定（见那几个模块的同一段说明），三处手动保持同步。
_CONNECTIONS_SECRET_PURPOSE = "connections"


class TelegramNotConfigured(AppError):
    """发不出消息：一条都没配，或者配了但没有一条生效的。"""

    status_code = 400
    code = "telegram_not_configured"


def _secret_key() -> str:
    cfg = settings()
    return derive_key(cfg.app_secret_key, salt=cfg.app_secret_salt, purpose=_CONNECTIONS_SECRET_PURPOSE)


def _secret_of(db, destination: ConnectionDTO) -> str:
    if not destination.has_secret:
        return ""
    return get_decrypted_secret(db, destination.id, secret_key=_secret_key())


def destination_purposes(destination: ConnectionDTO) -> tuple[str, ...]:
    """这条目的地的用途；没写过 = 只推送（旧数据不用迁移）。"""
    raw = destination.config.get("purposes")
    if not isinstance(raw, list) or not raw:
        return (PURPOSE_PUSH,)
    return tuple(str(x) for x in raw)


def _clean_purposes(purposes) -> list[str]:
    cleaned = [p for p in dict.fromkeys(purposes or [PURPOSE_PUSH]) if p in (PURPOSE_PUSH, PURPOSE_COMMAND)]
    return cleaned or [PURPOSE_PUSH]


def _is_push_target(destination: ConnectionDTO) -> bool:
    if not destination.enabled or PURPOSE_PUSH not in destination_purposes(destination):
        return False
    if destination.kind == TELEGRAM_CONNECTION_KIND:
        return bool(str(destination.config.get("chat_id") or "").strip())
    return destination.has_secret


def list_destinations(db, account_id: int) -> list[ConnectionDTO]:
    """这个账号所有推送类目的地（Telegram + Apprise，含停用的），按 id 排。"""
    rows: list[ConnectionDTO] = []
    for kind in DESTINATION_KINDS:
        rows.extend(list_connections(db, account_id=account_id, kind=kind))
    return sorted(rows, key=lambda row: row.id)


def default_push_destinations(db, account_id: int) -> list[ConnectionDTO]:
    """「跟随默认」时推送到哪些：**每种 kind 各取生效的那一条**（Telegram 的默认 + Apprise 的默认）。
    所以同时配了 Telegram 和 Discord 的人，没单独设过路由的意图两边都会收到。"""
    out: list[ConnectionDTO] = []
    for kind in DESTINATION_KINDS:
        rows = [row for row in list_connections(db, account_id=account_id, kind=kind) if _is_push_target(row)]
        chosen = next((row for row in rows if row.is_default), rows[0] if rows else None)
        if chosen is not None:
            out.append(chosen)
    return out


def list_push_targets(db, account_id: int) -> list[ConnectionDTO]:
    """所有此刻**能推送**的目的地（启用 + 用途含 push + 有凭据），路由下拉/校验用。"""
    return [row for row in list_destinations(db, account_id) if _is_push_target(row)]


def push_destination_by_name(db, account_id: int, name: str) -> ConnectionDTO | None:
    """按名字找一条**能推送**的目的地（命令/路由用名字指，全站没有 id 指法）。"""
    wanted = (name or "").strip()
    for row in list_destinations(db, account_id):
        if row.name == wanted and _is_push_target(row):
            return row
    return None


def list_telegram_destinations(db, account_id: int) -> list[ConnectionDTO]:
    """这个账号配过的所有 Telegram 目的地（含停用的）。"""
    return list_connections(db, account_id=account_id, kind=TELEGRAM_CONNECTION_KIND)


def active_telegram_destination(db, account_id: int) -> ConnectionDTO | None:
    """发消息此刻真正会用的那条：**在启用着的里面挑 `is_default`，没设过默认就
    用第一条启用的**——和 `features/mail_delivery.active_mail_profile` 一字不差。

    没填 chat_id 的那条不算候选——它发不出任何消息。
    """
    candidates = [row for row in list_telegram_destinations(db, account_id) if _is_push_target(row)]
    for row in candidates:
        if row.is_default:
            return row
    return candidates[0] if candidates else None


def _clean_telegram_fields(*, chat_id: str, thread_id: int | None, purposes=None) -> dict:
    value = (chat_id or "").strip()
    if not value:
        raise AppError("chat_id 不能为空")
    out = {"chat_id": value, "thread_id": int(thread_id) if thread_id else None}
    if purposes is not None:
        out["purposes"] = _clean_purposes(purposes)
    return out


def add_telegram_destination(
    db, *, account_id: int, name: str = "", chat_id: str, thread_id: int | None = None, bot_token: str,
    purposes=None,
) -> ConnectionDTO:
    """加一条 Telegram 目的地。这个账号的第一条自动设成生效的那条（和
    `add_mail_profile` 同一条理由：只配一个的人不该因为没点「设为生效」就
    发现发不出去）。"""
    config = _clean_telegram_fields(chat_id=chat_id, thread_id=thread_id, purposes=purposes)
    label = (name or "").strip() or config["chat_id"]
    # 只有「能推送」的目的地才自动当默认：纯命令话题抢了默认，推送就发进命令话题了
    first = (
        not any(_is_push_target(row) for row in list_telegram_destinations(db, account_id))
        and PURPOSE_PUSH in config.get("purposes", [PURPOSE_PUSH])
    )
    destination = create_connection(
        db,
        account_id=account_id,
        kind=TELEGRAM_CONNECTION_KIND,
        name=label,
        config=config,
        secret_plain=bot_token or None,
        secret_key=_secret_key() if bot_token else None,
        is_default=first,
    )
    db.commit()
    return destination


def _own_destination(
    db, *, account_id: int, destination_id: int, kinds: tuple[str, ...] = DESTINATION_KINDS,
) -> ConnectionDTO:
    destination = get_connection(db, destination_id)
    if destination.account_id != account_id or destination.kind not in kinds:
        raise ConnectionNotFound(f"这个账号下没有 id={destination_id} 的目的地")
    return destination


def add_apprise_destination(
    db, *, account_id: int, name: str, url: str, purposes=None,
) -> ConnectionDTO:
    """加一条 Apprise 目的地（URL 是密文，存在 secret 里）。每个账号第一条自动当默认。"""
    problem = validate_url(url)
    if problem:
        raise AppError(problem)
    label = (name or "").strip() or url.split("://", 1)[0]
    existing = list_connections(db, account_id=account_id, kind=APPRISE_CONNECTION_KIND)
    destination = create_connection(
        db, account_id=account_id, kind=APPRISE_CONNECTION_KIND, name=label,
        config={"purposes": _clean_purposes(purposes), "service": url.split("://", 1)[0].lower()},
        secret_plain=url.strip(), secret_key=_secret_key(), is_default=not existing,
    )
    db.commit()
    return destination


def set_destination_purposes(db, *, account_id: int, destination_id: int, purposes) -> ConnectionDTO:
    destination = _own_destination(db, account_id=account_id, destination_id=destination_id)
    config = {**destination.config, "purposes": _clean_purposes(purposes)}
    updated = update_connection(db, destination_id, config=config)
    db.commit()
    return updated


def send_to_destination(
    db, *, account_id: int, destination_id: int, text: str, html: bool = False, title: str | None = None,
    thread_id: int | None = None, transport=None, notify: Notify | None = None,
) -> dict:
    """往**指定**一条目的地发（不管是不是默认）。`html=True` = 正文是 HTML：Telegram 走
    `parse_mode=HTML`，Apprise 让库按目标平台转格式。失败抛 `TelegramError`/`AppriseError`/
    `TelegramNotConfigured`。"""
    destination = _own_destination(db, account_id=account_id, destination_id=destination_id)
    secret = _secret_of(db, destination)
    if not secret:
        raise TelegramNotConfigured("这条目的地没有配置凭据")
    if destination.kind == APPRISE_CONNECTION_KIND:
        return _apprise_send(destination.config, url=secret, text=text, title=title, html=html, notify=notify)
    return _telegram_send(
        destination.config, bot_token=secret, text=text, transport=transport,
        parse_mode="HTML" if html else None, thread_id=thread_id,
    )


def delete_telegram_destination(db, *, account_id: int, destination_id: int) -> None:
    _own_destination(db, account_id=account_id, destination_id=destination_id)
    delete_connection(db, destination_id)
    db.commit()


def set_default_telegram_destination(db, *, account_id: int, destination_id: int) -> ConnectionDTO:
    _own_destination(db, account_id=account_id, destination_id=destination_id)
    destination = set_default_connection(db, destination_id)
    db.commit()
    return destination


def set_telegram_destination_enabled(
    db, *, account_id: int, destination_id: int, enabled: bool,
) -> ConnectionDTO:
    """启用 / 停用。**传目标值，不是「翻一下」**——按钮是从一屏可能已经过期的 HTML 上点的
    （和 `set_mail_profile_enabled` 同一条理由）。"""
    _own_destination(db, account_id=account_id, destination_id=destination_id)
    updated = update_connection(db, destination_id, enabled=bool(enabled))
    db.commit()
    return updated


def check_telegram_destination(db, *, account_id: int, destination_id: int, transport=None) -> ProbeResult:
    """`getMe`——只验证 bot token，不发消息、不留痕迹。"""
    destination = _own_destination(db, account_id=account_id, destination_id=destination_id)
    secret = _secret_of(db, destination)
    if destination.kind == APPRISE_CONNECTION_KIND:
        result = run_check(lambda config: _apprise_check(config, url=secret or ""), destination.config)
    else:
        result = run_check(
            lambda config: _telegram_check(config, bot_token=secret or "", transport=transport),
            destination.config)
    record_check_result(db, destination.id, ok=result.ok, message=result.message)
    db.commit()
    return result


def _active_for_send(db, account_id: int) -> tuple[ConnectionDTO, str]:
    destination = active_telegram_destination(db, account_id)
    if destination is None:
        has_any = bool(list_telegram_destinations(db, account_id))
        raise TelegramNotConfigured(
            NO_ACTIVE_TELEGRAM_DESTINATION_ERROR if has_any else NO_TELEGRAM_DESTINATION_ERROR
        )
    bot_token = (get_decrypted_secret(db, destination.id, secret_key=_secret_key())
                 if destination.has_secret else "")
    if not bot_token:
        raise TelegramNotConfigured("这条 Telegram 目的地没有配置 bot token")
    return destination, bot_token


def destination_credentials(db, *, account_id: int, destination_id: int) -> tuple[ConnectionDTO, str]:
    """某条目的地 + 解密后的 bot token——给**自己收消息**的进程（Telegram 命令机器人）用，
    它不是"生效的那条推送目的地"，而是用户在设置里点名的一条。目的地不属于这个账号
    抛 `ConnectionNotFound`；没有 token 抛 `TelegramNotConfigured`。
    """
    destination = _own_destination(
        db, account_id=account_id, destination_id=destination_id, kinds=(TELEGRAM_CONNECTION_KIND,))
    bot_token = ""
    if destination.has_secret:
        bot_token = get_decrypted_secret(db, destination.id, secret_key=_secret_key())
    if not bot_token:
        raise TelegramNotConfigured("这条 Telegram 目的地没有配置 bot token")
    return destination, bot_token


def create_topic_for_destination(
    db, *, account_id: int, destination_id: int, name: str, transport=None,
) -> int:
    """在**指定**那条目的地所在的群里新建一个话题，返回 `message_thread_id`。和
    `create_forum_topic`（只认「生效的那条」）的区别是目的地由调用方点名——命令机器人要在
    推送群里再开一个话题，而推送目的地本身不能动。群必须开了话题功能、bot 要有「管理话题」权限，
    否则 Telegram 报错、包成 `TelegramError`。
    """
    destination, bot_token = destination_credentials(db, account_id=account_id, destination_id=destination_id)
    result = _telegram_create_forum_topic(
        destination.config, bot_token=bot_token, name=name, transport=transport)
    thread_id = (result or {}).get("message_thread_id")
    if not thread_id:
        raise TelegramError("Telegram 没返回话题 id（这个群开了话题功能吗？）")
    return thread_id


def delete_topic_for_destination(
    db, *, account_id: int, destination_id: int, thread_id: int, transport=None,
) -> None:
    """删掉指定目的地所在群里的某个话题（连消息）。话题已经不在了也算成功。
    bot 要有「管理话题」权限，否则抛 `TelegramError`。
    """
    destination, bot_token = destination_credentials(db, account_id=account_id, destination_id=destination_id)
    try:
        _telegram_delete_forum_topic(
            bot_token=bot_token, chat_id=str(destination.config.get("chat_id") or ""),
            thread_id=thread_id, transport=transport)
    except TelegramError as exc:
        if "TOPIC_ID_INVALID" in str(exc) or "not found" in str(exc).lower():
            return
        raise


def send_telegram_message(
    db, *, account_id: int, text: str, transport=None,
    parse_mode: str | None = None, thread_id: int | None = None,
) -> dict:
    """用生效的那条 Telegram 目的地发一条文本消息。

    没有可用的目的地抛 `TelegramNotConfigured`，发失败抛 `TelegramError`。
    **同步发**，和 `send_mail` 同一条理由。`parse_mode` 原样转发给适配器，
    默认不传（纯文本）——调用方（比如 `app.worker.intent_pipeline`）自己
    负责转义/配平标签。`thread_id` 同理原样转发，不传就落到这条目的地
    自己配的默认话题（旧行为）——调用方传了就发到那个具体话题，比如某个
    intent 专属的话题。
    """
    destination, bot_token = _active_for_send(db, account_id)
    return _telegram_send(
        destination.config, bot_token=bot_token, text=text, transport=transport,
        parse_mode=parse_mode, thread_id=thread_id,
    )


def create_forum_topic(db, *, account_id: int, name: str, transport=None) -> int:
    """在生效的那条 Telegram 目的地（必须是开了话题功能的群）建一个新话题，
    返回 `message_thread_id`——配合 `send_telegram_message(thread_id=...)`
    就能把某一类推送单独发到这个话题里，不跟其它内容混在一条消息流里。

    这里不做"同名话题已存在就复用"的去重：Telegram 的话题之间本来就允许
    重名，查重需要先拉全量话题列表（Bot API 没有现成的"按名字查"），这次
    不做——调用方（`app.worker.intent_pipeline` 的 `cmd=mktopic`）自己负责
    "这个 intent 已经建过话题就不再建"，靠的是把 `message_thread_id`
    存回 `domain.intents.Intent.telegram_thread_id`，不是靠这里查重。
    """
    destination, bot_token = _active_for_send(db, account_id)
    result = _telegram_create_forum_topic(
        destination.config, bot_token=bot_token, name=name, transport=transport)
    return result["message_thread_id"]


__all__ = [
    "APPRISE_CONNECTION_KIND",
    "AppriseError",
    "DESTINATION_KINDS",
    "PURPOSE_COMMAND",
    "PURPOSE_PUSH",
    "add_apprise_destination",
    "default_push_destinations",
    "destination_purposes",
    "list_destinations",
    "list_push_targets",
    "push_destination_by_name",
    "send_to_destination",
    "set_destination_purposes",
    "NO_ACTIVE_TELEGRAM_DESTINATION_ERROR",
    "NO_TELEGRAM_DESTINATION_ERROR",
    "TELEGRAM_CONNECTION_KIND",
    "TelegramError",
    "TelegramNotConfigured",
    "active_telegram_destination",
    "add_telegram_destination",
    "check_telegram_destination",
    "create_forum_topic",
    "create_topic_for_destination",
    "delete_telegram_destination",
    "destination_credentials",
    "list_telegram_destinations",
    "send_telegram_message",
    "set_default_telegram_destination",
    "set_telegram_destination_enabled",
]


# ── 机器人令牌：看是哪个机器人、一起换令牌 ─────────────────────────────────────

def bot_id_of(token: str) -> str:
    """机器人的编号（令牌冒号前那段，不是密码）；没有令牌返回空串。"""
    return token.split(":", 1)[0].strip() if token and ":" in token else ""


def destination_bot_ids(db, account_id: int) -> dict[int, str]:
    """每条 Telegram 目的地用的是哪个机器人（编号）。同一个机器人编号相同——设置页用它标出「谁和谁共用」。"""
    return {row.id: bot_id_of(_secret_of(db, row)) for row in list_telegram_destinations(db, account_id)}


def replace_bot_token(db, *, account_id: int, destination_id: int, new_token: str, transport=None) -> int:
    """给这条目的地换令牌，并且**同一个令牌的其他目的地一起换**（它们是同一个机器人，令牌换了不能只换一半）。
    先用新令牌调 `getMe` 验证，不能用就一条都不改。返回改了几条。"""
    destination = _own_destination(
        db, account_id=account_id, destination_id=destination_id, kinds=(TELEGRAM_CONNECTION_KIND,))
    old = _secret_of(db, destination)
    new_token = new_token.strip()
    if not new_token:
        raise TelegramNotConfigured("新令牌不能是空的")
    if old == new_token:
        raise TelegramNotConfigured("新令牌和现在的一样")
    result = _telegram_check(destination.config, bot_token=new_token, transport=transport)
    if not result.ok:
        raise TelegramError(f"新令牌不能用，一条都没改：{result.message}")
    changed = 0
    for row in list_telegram_destinations(db, account_id):
        if old and _secret_of(db, row) == old or row.id == destination_id:
            rotate_secret(db, row.id, secret_plain=new_token, secret_key=_secret_key())
            changed += 1
    db.commit()
    return changed
