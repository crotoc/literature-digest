"""features/chat_delivery 的测试。

**不开真连接**：`check_telegram_destination`/`send_telegram_message` 都收一个
`transport=`，这里用 `httpx.MockTransport` 记账，不发真实网络请求。bot token
那条路走的是**真的加解密**（和 `features/mail_delivery` 同一条理由：存进去的
token 能原样取回来发出去，正是这一层要保证的事，换成桩就什么都没验到）。
"""

import json

import httpx
import pytest

from adapters.delivery.telegram import TelegramError
from domain.connections import list_connections
from features.chat_delivery import (
    NO_TELEGRAM_DESTINATION_ERROR,
    TelegramNotConfigured,
    active_telegram_destination,
    add_telegram_destination,
    check_telegram_destination,
    create_forum_topic,
    delete_telegram_destination,
    list_telegram_destinations,
    send_telegram_message,
    set_default_telegram_destination,
)
from infra.errors import AppError

ACCOUNT = 1


def _add(db, account_id=ACCOUNT, **overrides):
    kwargs = {"name": "", "chat_id": "12345", "thread_id": None, "bot_token": "bot-token-abc"}
    kwargs.update(overrides)
    return add_telegram_destination(db, account_id=account_id, **kwargs)


def _ok_transport(expected_method="sendMessage"):
    def handler(request: httpx.Request) -> httpx.Response:
        assert expected_method in str(request.url)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    return httpx.MockTransport(handler)


def _failing_transport(description="Unauthorized"):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"ok": False, "description": description})

    return httpx.MockTransport(handler)


def test_add_first_destination_becomes_default(db):
    destination = _add(db)
    assert destination.is_default is True
    assert destination.config["chat_id"] == "12345"
    assert destination.has_secret is True


def test_add_requires_chat_id(db):
    with pytest.raises(AppError):
        _add(db, chat_id="")


def test_active_destination_picks_default_among_enabled(db):
    first = _add(db, chat_id="111")
    second = _add(db, chat_id="222")
    set_default_telegram_destination(db, account_id=ACCOUNT, destination_id=second.id)
    active = active_telegram_destination(db, ACCOUNT)
    assert active.id == second.id
    assert first.id != second.id


def test_active_destination_none_when_not_configured(db):
    assert active_telegram_destination(db, ACCOUNT) is None


def test_send_message_success(db):
    _add(db)
    result = send_telegram_message(db, account_id=ACCOUNT, text="hello", transport=_ok_transport())
    assert result["message_id"] == 42


def test_send_message_without_destination_raises_not_configured(db):
    with pytest.raises(TelegramNotConfigured, match=NO_TELEGRAM_DESTINATION_ERROR):
        send_telegram_message(db, account_id=ACCOUNT, text="hello")


def test_send_message_bad_token_raises_telegram_error(db):
    _add(db)
    with pytest.raises(TelegramError):
        send_telegram_message(db, account_id=ACCOUNT, text="hello", transport=_failing_transport())


def test_check_destination_records_result(db):
    destination = _add(db)
    result = check_telegram_destination(
        db, account_id=ACCOUNT, destination_id=destination.id,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"ok": True, "result": {"username": "ld_bot"}})
        ),
    )
    assert result.ok is True
    rows = list_connections(db, account_id=ACCOUNT, kind="telegram_destination")
    row = next(r for r in rows if r.id == destination.id)
    assert row.last_check_ok is True


def test_send_message_forwards_explicit_thread_id(db):
    """调用方传的 `thread_id`（比如某个 intent 专属话题）要原样进请求体
    的 `message_thread_id`——不是被目的地自己配的默认话题盖过去。"""
    _add(db)
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    send_telegram_message(
        db, account_id=ACCOUNT, text="hello", thread_id=777,
        transport=httpx.MockTransport(handler),
    )
    assert captured["body"]["message_thread_id"] == 777


def test_create_forum_topic_returns_thread_id(db):
    _add(db)

    def handler(request: httpx.Request) -> httpx.Response:
        assert "createForumTopic" in str(request.url)
        return httpx.Response(200, json={"ok": True, "result": {
            "message_thread_id": 42, "name": "我的话题",
        }})

    thread_id = create_forum_topic(
        db, account_id=ACCOUNT, name="我的话题", transport=httpx.MockTransport(handler))
    assert thread_id == 42


def test_create_forum_topic_without_destination_raises_not_configured(db):
    with pytest.raises(TelegramNotConfigured, match=NO_TELEGRAM_DESTINATION_ERROR):
        create_forum_topic(db, account_id=ACCOUNT, name="我的话题")


def test_delete_destination_only_own_account(db):
    destination = _add(db)
    from domain.connections import ConnectionNotFound

    with pytest.raises(ConnectionNotFound):
        delete_telegram_destination(db, account_id=999, destination_id=destination.id)
    delete_telegram_destination(db, account_id=ACCOUNT, destination_id=destination.id)
    assert list_telegram_destinations(db, ACCOUNT) == []
