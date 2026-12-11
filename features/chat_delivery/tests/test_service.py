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


# ── 机器人编号、一起换令牌 ──────────────────────────────────────────────────

def _getme(ok=True, username="newbot"):
    def handler(request: httpx.Request) -> httpx.Response:
        assert "getMe" in str(request.url)
        if ok:
            return httpx.Response(200, json={"ok": True, "result": {"username": username}})
        return httpx.Response(401, json={"ok": False, "description": "Unauthorized"})

    return httpx.MockTransport(handler)


def test_bot_ids_show_who_shares_a_bot(db):
    from features.chat_delivery import destination_bot_ids
    a = _add(db, bot_token="111:AAA", chat_id="-1001")
    b = _add(db, bot_token="111:AAA", chat_id="-1002", thread_id=5)
    c = _add(db, bot_token="222:BBB", chat_id="-1003")
    assert destination_bot_ids(db, ACCOUNT) == {a.id: "111", b.id: "111", c.id: "222"}


def test_replacing_a_token_updates_every_destination_that_shares_it(db):
    from features.chat_delivery import destination_credentials, replace_bot_token
    a = _add(db, bot_token="111:AAA", chat_id="-1001")
    b = _add(db, bot_token="111:AAA", chat_id="-1002", thread_id=5)
    other = _add(db, bot_token="222:BBB", chat_id="-1003")
    assert replace_bot_token(db, account_id=ACCOUNT, destination_id=a.id, new_token="111:NEW", transport=_getme()) == 2
    assert [destination_credentials(db, account_id=ACCOUNT, destination_id=x.id)[1] for x in (a, b, other)] == [
        "111:NEW", "111:NEW", "222:BBB"]


def test_a_token_that_fails_getme_changes_nothing(db):
    from adapters.delivery.telegram import TelegramError as Err
    from features.chat_delivery import destination_credentials, replace_bot_token
    a = _add(db, bot_token="111:AAA")
    with pytest.raises(Err, match="一条都没改"):
        replace_bot_token(db, account_id=ACCOUNT, destination_id=a.id, new_token="111:BAD", transport=_getme(ok=False))
    assert destination_credentials(db, account_id=ACCOUNT, destination_id=a.id)[1] == "111:AAA"


def test_replacing_with_nothing_or_the_same_token_is_refused(db):
    from features.chat_delivery import replace_bot_token
    a = _add(db, bot_token="111:AAA")
    for token in ("  ", "111:AAA"):
        with pytest.raises(TelegramNotConfigured):
            replace_bot_token(db, account_id=ACCOUNT, destination_id=a.id, new_token=token, transport=_getme())


def test_another_accounts_destination_cannot_be_touched(db):
    from domain.connections import ConnectionNotFound
    from features.chat_delivery import replace_bot_token
    mine = _add(db, account_id=2, bot_token="111:AAA")
    with pytest.raises(ConnectionNotFound):
        replace_bot_token(db, account_id=ACCOUNT, destination_id=mine.id, new_token="111:NEW", transport=_getme())
