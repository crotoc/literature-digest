"""features/chat_delivery 的测试。

**不开真连接**：`check_telegram_destination`/`send_telegram_message` 都收一个
`transport=`，这里用 `httpx.MockTransport` 记账，不发真实网络请求。bot token
那条路走的是**真的加解密**（和 `features/mail_delivery` 同一条理由：存进去的
token 能原样取回来发出去，正是这一层要保证的事，换成桩就什么都没验到）。
"""


import httpx
import pytest

from adapters.delivery.telegram import TelegramError
from features.chat_delivery import (
    NO_TELEGRAM_DESTINATION_ERROR,
    TelegramNotConfigured,
    add_telegram_destination,
    delete_telegram_destination,
    list_telegram_destinations,
    send_telegram_message,
)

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


def test_delete_destination_only_own_account(db):
    destination = _add(db)
    from domain.connections import ConnectionNotFound

    with pytest.raises(ConnectionNotFound):
        delete_telegram_destination(db, account_id=999, destination_id=destination.id)
    delete_telegram_destination(db, account_id=ACCOUNT, destination_id=destination.id)
    assert list_telegram_destinations(db, ACCOUNT) == []
