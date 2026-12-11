"""推送路由：解析（选过/默认/回落）、扇出、Telegram 话题懒创建、Apprise 目的地、用途过滤。"""

import json

import httpx
import pytest

from app.shell.push_routing import route_push
from domain.connections import models as _connections_models  # noqa: F401
from domain.intents import (
    create_intent,
    get_intent,
    list_intent_destination_ids,
    set_intent_destinations,
)
from domain.intents import models as _intents_models  # noqa: F401
from domain.rooms import KIND_INTENT, get_room
from domain.rooms import models as _rooms_models  # noqa: F401
from features.chat_delivery import (
    PURPOSE_COMMAND,
    add_apprise_destination,
    add_telegram_destination,
    set_telegram_destination_enabled,
)
from infra.db import new_memory_session

ACCOUNT = 1
DISCORD = "discord://123456789012345678/abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab"


@pytest.fixture()
def db():
    session = new_memory_session()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def intent(db):
    row = create_intent(db, account_id=ACCOUNT, name="阿尔茨海默", question_text="AD 的新进展")
    db.commit()
    return get_intent(db, row.id)


class Telegram:
    """假 Telegram：记下每个方法的 body；createForumTopic 可配成成功/被拒/断网。"""

    def __init__(self, topic="ok"):
        self.calls = []
        self.topic = topic

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        self.calls.append((method, json.loads(request.content or b"{}")))
        if method == "createForumTopic":
            if self.topic == "network":
                raise httpx.ConnectError("down")
            if self.topic == "reject":
                return httpx.Response(400, json={"ok": False, "description": "the chat is not a forum"})
            return httpx.Response(200, json={"ok": True, "result": {"message_thread_id": 777}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    def sent(self):
        return [body for method, body in self.calls if method == "sendMessage"]

    def made(self):
        return [m for m, _ in self.calls if m == "createForumTopic"]


class Notifier:
    def __init__(self, ok=True):
        self.sent = []
        self.ok = ok

    def __call__(self, url, body, title, html):
        self.sent.append((url, body, html))
        return self.ok


def _push(db, intent, tg, notify=None):
    return route_push(db, account_id=ACCOUNT, intent=intent, text="<b>hi</b>",
                      transport=httpx.MockTransport(tg), notify=notify)


def test_without_a_route_it_follows_the_default_and_makes_the_topic_lazily(db, intent):
    add_telegram_destination(db, account_id=ACCOUNT, chat_id="-100", bot_token="t")
    tg = Telegram()
    results = _push(db, intent, tg)
    assert [(r.destination, r.ok) for r in results] == [("-100", True)]
    assert tg.made() == ["createForumTopic"]
    assert tg.sent()[0]["message_thread_id"] == 777 and tg.sent()[0]["parse_mode"] == "HTML"
    _push(db, intent, tg)                                     # 第二次直接用缓存，不再建
    assert tg.made() == ["createForumTopic"] and tg.sent()[1]["message_thread_id"] == 777


def test_topic_rejected_by_telegram_falls_back_and_is_not_retried(db, intent):
    destination = add_telegram_destination(db, account_id=ACCOUNT, chat_id="-100", thread_id=5, bot_token="t")
    tg = Telegram(topic="reject")
    first = _push(db, intent, tg)
    assert first[0].ok and "没能建专属话题" in first[0].detail
    assert tg.sent()[0]["message_thread_id"] == 5            # 退回目的地自己配的话题
    _push(db, intent, tg)
    assert len(tg.made()) == 1                               # 被拒过就不再试
    assert get_room(db, ACCOUNT, KIND_INTENT, intent.id, destination.id) == 0


def test_network_failure_while_making_the_topic_is_retried_next_time(db, intent):
    add_telegram_destination(db, account_id=ACCOUNT, chat_id="-100", bot_token="t")
    tg = Telegram(topic="network")
    _push(db, intent, tg)
    _push(db, intent, tg)
    assert len(tg.made()) == 2


def test_fan_out_to_telegram_and_apprise_and_failures_are_independent(db, intent):
    add_telegram_destination(db, account_id=ACCOUNT, chat_id="-100", bot_token="t")
    add_apprise_destination(db, account_id=ACCOUNT, name="我的 Discord", url=DISCORD)
    tg, notify = Telegram(), Notifier(ok=False)
    results = _push(db, intent, tg, notify)
    assert {(r.destination, r.ok) for r in results} == {("-100", True), ("我的 Discord", False)}
    assert len(tg.sent()) == 1 and notify.sent[0][2] is True   # Apprise 收到 HTML 标记
    assert DISCORD not in " ".join(r.detail for r in results)  # 失败信息里没有 URL（含 token）


def test_an_explicit_route_beats_the_default(db, intent):
    add_telegram_destination(db, account_id=ACCOUNT, chat_id="-100", bot_token="t")
    discord = add_apprise_destination(db, account_id=ACCOUNT, name="D", url=DISCORD)
    set_intent_destinations(db, intent.id, [discord.id])
    tg, notify = Telegram(), Notifier()
    results = _push(db, intent, tg, notify)
    assert [r.destination for r in results] == ["D"] and tg.calls == []


def test_chosen_but_unusable_destinations_fall_back_to_default_with_a_note(db, intent):
    add_telegram_destination(db, account_id=ACCOUNT, chat_id="-100", bot_token="t")
    discord = add_apprise_destination(db, account_id=ACCOUNT, name="D", url=DISCORD)
    set_intent_destinations(db, intent.id, [discord.id])
    from features.chat_delivery import set_telegram_destination_enabled as _enable
    _enable(db, account_id=ACCOUNT, destination_id=discord.id, enabled=False)
    results = _push(db, intent, Telegram(), Notifier())
    assert results[0].destination == "-100" and "已发到默认" in results[0].detail


def test_a_command_only_destination_is_never_a_push_target(db, intent):
    add_telegram_destination(db, account_id=ACCOUNT, chat_id="-100", thread_id=9, bot_token="t",
                             purposes=[PURPOSE_COMMAND])
    results = _push(db, intent, Telegram())
    assert not results[0].ok and "没有可用的推送目的地" in results[0].detail


def test_the_command_destination_does_not_steal_the_default_from_a_push_one(db, intent):
    add_telegram_destination(db, account_id=ACCOUNT, name="cmd", chat_id="-100", thread_id=9,
                             bot_token="t", purposes=[PURPOSE_COMMAND])
    push = add_telegram_destination(db, account_id=ACCOUNT, name="push", chat_id="-200", bot_token="t")
    assert push.is_default
    tg = Telegram()
    assert [r.destination for r in _push(db, intent, tg)] == ["push"]


def test_two_selections_pointing_at_the_same_chat_and_topic_send_once(db, intent):
    a = add_telegram_destination(db, account_id=ACCOUNT, name="a", chat_id="-100", thread_id=5, bot_token="t")
    b = add_telegram_destination(db, account_id=ACCOUNT, name="b", chat_id="-100", thread_id=5, bot_token="t")
    set_intent_destinations(db, intent.id, [a.id, b.id])
    tg = Telegram(topic="reject")
    _push(db, intent, tg)
    assert len(tg.sent()) == 1


def test_set_destinations_replaces_the_whole_set_and_empty_means_default(db, intent):
    assert set_intent_destinations(db, intent.id, [3, 4, 3]) == [3, 4]
    set_intent_destinations(db, intent.id, [4])
    assert list_intent_destination_ids(db, intent.id) == [4]
    set_intent_destinations(db, intent.id, [])
    assert list_intent_destination_ids(db, intent.id) == []


def test_apprise_refuses_generic_webhook_schemes_and_junk(db):
    from infra.errors import AppError
    for bad in ("json://10.0.0.1/x", "http://169.254.169.254", "bogus://x", "no-scheme"):
        with pytest.raises(AppError):
            add_apprise_destination(db, account_id=ACCOUNT, name="x", url=bad)


def test_disabling_the_only_destination_means_nothing_to_push_to(db, intent):
    d = add_telegram_destination(db, account_id=ACCOUNT, chat_id="-100", bot_token="t")
    set_telegram_destination_enabled(db, account_id=ACCOUNT, destination_id=d.id, enabled=False)
    assert not _push(db, intent, Telegram())[0].ok
