"""通道层：Telegram 的翻译/白名单，以及「换一个平台，Agent 和 runner 不用改」。"""

import json
import threading

import httpx

from app.bot.channels import ChannelError, Event, MemoryChannel, TelegramChannel
from app.bot.config import BotConfig
from app.bot.runner import AccountBot
from features.command_planner import Plan

CHAT = "-100123"


def _tg(handler=None, **kw):
    return TelegramChannel(bot_token="1:A", chat_id=CHAT, transport=httpx.MockTransport(
        handler or (lambda r: httpx.Response(200, json={"ok": True, "result": []}))), **kw)


def test_telegram_translates_text_and_drops_other_chats_and_bots():
    ch = _tg()
    post = {"chat": {"id": -100123}, "text": "hi", "message_thread_id": 5}
    assert ch.translate({"channel_post": post}) == Event("text", 5, text="hi")
    assert ch.translate({"channel_post": {**post, "chat": {"id": 9}}}) is None
    assert ch.translate({"message": {**post, "from": {"is_bot": True}}}) is None
    assert ch.translate({"message": {"chat": {"id": -100123}, "photo": []}}) is None


def test_telegram_translates_a_button_press_with_an_ack_handle():
    ch = _tg()
    event = ch.translate({"callback_query": {"id": "cb", "data": "ok:k1", "message": {
        "chat": {"id": -100123}, "message_id": 8, "message_thread_id": 3}}})
    assert (event.kind, event.room, event.data, event.ack) == ("button", 3, "ok:k1", ("cb", "-100123", 8))


def test_telegram_poll_advances_the_cursor_and_wraps_failures():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": [
            {"update_id": 41, "channel_post": {"chat": {"id": -100123}, "text": "a"}}]})

    ch = _tg(handler)
    assert [e.text for e in ch.poll(busy=False)] == ["a"] and ch.cursor == 42
    ch.poll(busy=True)
    assert seen[1]["offset"] == 42
    bad = _tg(lambda r: httpx.Response(500, json={"ok": False, "description": "boom"}))
    try:
        bad.poll(busy=False)
    except ChannelError:
        pass
    else:
        raise AssertionError("should raise ChannelError")


def test_supports_rooms_only_when_a_command_topic_is_configured():
    assert not _tg().supports_rooms
    assert _tg(command_room=5).supports_rooms


class _Exe:
    def commands(self):
        return [{"name": "ls", "level": "read", "help": "", "params": {}}]

    def call(self, cmd, params=None):
        return {"result": {"n": 1}, "message": "ok"}


def _bot(channel, plans):
    bot = AccountBot(BotConfig(account_id=1, destination_id=1), api_base="x", stop=threading.Event(),
                     planner=lambda messages, commands: plans.pop(0))
    return bot, bot._make_agent(_Exe(), channel)


def test_agent_and_runner_work_on_a_platform_that_is_not_telegram():
    """内存通道没有话题、没有按钮：同一套 Agent/runner 照样跑通一句命令。"""
    channel = MemoryChannel(max_text=2000)
    bot, agent = _bot(channel, [Plan(action="run", cmd="ls", params={}, say="列一下"),
                                Plan(action="reply", cmd="", params={}, say="好了")])
    channel.inbox.append(Event("text", None, text="列出文献"))
    for event in channel.poll(busy=False):
        bot._handle(agent, channel, event)
    assert "好了" in channel.texts()[-1]
    assert not agent.open_room and agent.max_text == 2000


def test_long_replies_are_split_to_the_channel_limit():
    channel = MemoryChannel(max_text=100)
    bot, agent = _bot(channel, [Plan(action="reply", cmd="", params={}, say="字" * 250)])
    bot._handle(agent, channel, Event("text", None, text="说"))
    assert len(channel.sent) == 3 and all(len(t) <= 100 for t in channel.texts())


def test_rooms_are_opened_and_closed_through_the_channel():
    channel = MemoryChannel(command_room=7, rooms=True)
    _bot_, agent = _bot(channel, [])
    assert agent.open_room(" t") == 101 and channel.opened == [" t"]


def test_a_button_press_is_acked_through_the_channel():
    channel = MemoryChannel()
    bot, agent = _bot(channel, [])
    event = Event("button", None, data="ok:nope", ack="h")
    bot._handle(agent, channel, event)
    assert channel.acked == [(event, "这个按钮已过期")]


def test_telegram_room_link_points_at_the_topic_in_a_supergroup():
    channel = TelegramChannel(bot_token="t", chat_id="-1004313500643", command_room=64)
    assert channel.room_link(85) == "https://t.me/c/4313500643/85"


def test_telegram_room_link_is_none_for_a_plain_chat():
    assert TelegramChannel(bot_token="t", chat_id="746078961").room_link(1) is None
