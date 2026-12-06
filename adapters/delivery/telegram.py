"""Telegram Bot API 发信适配器。

和 `adapters/delivery/smtp` 同一个形状：**不 import 任何 domain/features**
（lint 规则 2），只认"一份配置 + 一段文本"，bot token 怎么解密、发给谁不是
这里的知识。`check()` 满足 `caps.probe.CheckFn` 协议。

2026-11-17 新增——`domain/connections` 的 `telegram_destination` kind 早就
定义了，但从没有一个真正发消息的适配器消费它（见
`refs/browser-extension-v3-revival.md`）。这是那个缺口的最小补齐：一次
Bot API `sendMessage` POST，没有多目的地、没有"编辑已发消息"（v1 遗留的
那个能力，这次明确不做，见同一份 ref 的"明确不做"）。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from caps.probe import ProbeResult, fail, ok

#: 发消息和测试连接的超时（秒）。和 smtp 适配器同一条理由：这是在请求里
#: 同步做的，没有超时就是让用户的浏览器一直转圈。
TIMEOUT_SECONDS = 15

API_BASE = "https://api.telegram.org"


class TelegramError(RuntimeError):
    """发消息失败。消息是给人看的，**不包含 bot token**。"""


def _api_url(bot_token: str, method: str) -> str:
    return f"{API_BASE}/bot{bot_token}/{method}"


def _chat_payload(config: Mapping[str, Any], text: str, *, parse_mode: str | None, thread_id: int | None) -> dict:
    chat_id = str(config.get("chat_id") or "").strip()
    if not chat_id:
        raise TelegramError("没有配置 chat_id")
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    # ★ 显式传的 `thread_id`（比如某个 intent 专属话题）优先于这条目的地
    # 自己配置的默认话题——不是"配置错了就忽略"，是两个不同的调用场景：
    # 目的地的 `thread_id` 答"这条目的地默认发到哪个话题"，调用方传的
    # `thread_id` 答"这一条消息要发到哪个话题"，后者更具体。
    effective_thread_id = thread_id if thread_id is not None else config.get("thread_id")
    if effective_thread_id:
        payload["message_thread_id"] = effective_thread_id
    if parse_mode:
        payload["parse_mode"] = parse_mode
    return payload


def _post(
    bot_token: str, method: str, payload: dict, *, transport=None, timeout: float = TIMEOUT_SECONDS
) -> dict:
    client = httpx.Client(transport=transport, timeout=timeout) if transport else httpx.Client(timeout=timeout)
    with client:
        try:
            response = client.post(_api_url(bot_token, method), json=payload)
        except httpx.HTTPError as exc:
            raise TelegramError(f"连接 Telegram 失败：{exc}") from exc
    data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    if not data.get("ok"):
        raise TelegramError(data.get("description") or f"Telegram 返回 {response.status_code}")
    return data.get("result", {})


def send(
    config: Mapping[str, Any], *, bot_token: str, text: str, transport=None,
    parse_mode: str | None = None, thread_id: int | None = None,
) -> dict:
    """发一条文本消息，返回 Telegram 回的 `result`（含 `message_id`）。

    失败（token 不对、chat_id 不对、被限流……）统一包成 `TelegramError`，
    消息取 Telegram 返回的 `description`——那句话本身就是给人看的诊断。

    `parse_mode` 不传就是旧行为（纯文本，Telegram 仍会自动识别 URL/hashtag
    这类"实体"，和 `parse_mode` 无关）；传 `"HTML"` 时调用方必须自己保证
    `text` 里的标签配对、特殊字符已转义——这里不做任何转义，因为纯文本
    调用方（比如浏览器扩展那条推送）完全不受影响。`thread_id` 同理，不传
    就落到 `config` 自己配的那个（旧行为）。
    """
    if not bot_token.strip():
        raise TelegramError("没有配置 bot token")
    payload = _chat_payload(config, text, parse_mode=parse_mode, thread_id=thread_id)
    return _post(bot_token, "sendMessage", payload, transport=transport)


def create_forum_topic(
    config: Mapping[str, Any], *, bot_token: str, name: str, icon_color: int | None = None, transport=None,
) -> dict:
    """`createForumTopic`——建一个新话题，返回的 `result` 里带
    `message_thread_id`（之后 `send()`/`_chat_payload` 的 `thread_id` 就是
    这个值）。前提是这个 bot 在群里有"管理话题"权限，群本身要是开了话题
    功能的超级群（`is_forum=true`）——权限不够 Telegram 会直接回错误，
    包成 `TelegramError` 就看得出"是权限问题不是代码问题"。
    """
    if not bot_token.strip():
        raise TelegramError("没有配置 bot token")
    chat_id = str(config.get("chat_id") or "").strip()
    if not chat_id:
        raise TelegramError("没有配置 chat_id")
    payload: dict[str, Any] = {"chat_id": chat_id, "name": name}
    if icon_color is not None:
        payload["icon_color"] = icon_color
    return _post(bot_token, "createForumTopic", payload, transport=transport)


def close_forum_topic(*, bot_token: str, chat_id: str, thread_id: int, transport=None) -> None:
    """`closeForumTopic`——聊完把话题关掉（保留历史，普通成员不能再发）。"""
    if not bot_token.strip():
        raise TelegramError("没有配置 bot token")
    _post(bot_token, "closeForumTopic", {"chat_id": chat_id, "message_thread_id": thread_id}, transport=transport)


def delete_forum_topic(*, bot_token: str, chat_id: str, thread_id: int, transport=None) -> None:
    """`deleteForumTopic`——连话题带里面的消息一起删掉（不可恢复）。"""
    if not bot_token.strip():
        raise TelegramError("没有配置 bot token")
    _post(bot_token, "deleteForumTopic", {"chat_id": chat_id, "message_thread_id": thread_id}, transport=transport)


def check(config: Mapping[str, Any], *, bot_token: str = "", transport=None) -> ProbeResult:
    """`getMe`——只验证 bot token 本身有效，不发任何消息（不往 chat 里留痕迹）。"""
    if not bot_token.strip():
        return fail("没有配置 bot token")
    client = (httpx.Client(transport=transport, timeout=TIMEOUT_SECONDS) if transport
              else httpx.Client(timeout=TIMEOUT_SECONDS))
    with client:
        try:
            response = client.get(_api_url(bot_token, "getMe"))
        except httpx.HTTPError as exc:
            return fail(f"连接 Telegram 失败：{exc}")
    data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    if not data.get("ok"):
        return fail(data.get("description") or f"Telegram 返回 {response.status_code}")
    bot_name = (data.get("result") or {}).get("username", "")
    return ok(f"已连接到 @{bot_name}" if bot_name else "token 有效", bot_username=bot_name)


# ── 收消息（命令机器人用）────────────────────────────────────────────────────

#: `getUpdates` 长轮询让 Telegram 最多挂多少秒才回空。HTTP 超时必须比它大，不然
#: 正常的"没有新消息"会被当成连接超时。
LONG_POLL_SECONDS = 25


def get_updates(
    bot_token: str, *, offset: int | None = None, poll_seconds: int = LONG_POLL_SECONDS, transport=None,
) -> list[dict]:
    """`getUpdates` 长轮询。只订阅命令机器人关心的三类：频道消息、普通消息、按钮回调。

    `offset` = 已处理的最大 `update_id` + 1：Telegram 据此丢掉已确认的更新。
    """
    if not bot_token.strip():
        raise TelegramError("没有配置 bot token")
    payload: dict[str, Any] = {
        "timeout": poll_seconds,
        "allowed_updates": ["channel_post", "message", "callback_query"],
    }
    if offset is not None:
        payload["offset"] = offset
    result = _post(bot_token, "getUpdates", payload, transport=transport, timeout=poll_seconds + 10)
    return result if isinstance(result, list) else []


def send_message(
    bot_token: str, *, chat_id: str, text: str, reply_markup: dict | None = None,
    thread_id: int | None = None, transport=None,
) -> dict:
    """给命令机器人用的发信：比 `send()` 多一个 `reply_markup`（内联按钮），且 `chat_id`
    显式给（命令频道不一定是"生效的那条"推送目的地）。纯文本，不用 parse_mode。"""
    if not bot_token.strip():
        raise TelegramError("没有配置 bot token")
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    if thread_id:
        payload["message_thread_id"] = thread_id
    return _post(bot_token, "sendMessage", payload, transport=transport)


def answer_callback(bot_token: str, *, callback_query_id: str, text: str = "", transport=None) -> None:
    """`answerCallbackQuery`——点了按钮后让那个转圈停下来。"""
    _post(bot_token, "answerCallbackQuery",
          {"callback_query_id": callback_query_id, "text": text[:180]}, transport=transport)


def remove_buttons(bot_token: str, *, chat_id: str, message_id: int, transport=None) -> None:
    """点过的按钮摘掉（防止重复点）。消息已被删/已无按钮时 Telegram 会报错，这里吞掉。"""
    try:
        _post(bot_token, "editMessageReplyMarkup",
              {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
              transport=transport)
    except TelegramError:
        pass


__all__ = [
    "LONG_POLL_SECONDS",
    "TelegramError",
    "answer_callback",
    "check",
    "close_forum_topic",
    "create_forum_topic",
    "get_updates",
    "remove_buttons",
    "send",
    "send_message",
]
