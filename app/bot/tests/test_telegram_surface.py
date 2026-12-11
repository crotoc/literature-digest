"""Telegram 窗口：同一份对话记录的第二个显示位置。用内存库 + `MockTransport` 记下发往 Telegram 的每个请求。"""

import json
import threading

import httpx
import pytest

from app.bot import telegram_surface as surface_module
from app.bot.channels import Event
from app.bot.config import BotConfig
from app.bot.telegram_surface import TelegramSurface
from domain.accounts import AccountNotFound  # noqa: F401 — 保证 accounts 模型已注册
from domain.ai_control import (
    bind_chat_thread,
    claim_pending,
    close_room,
    get_room,
    list_messages,
    open_room,
    post_agent_message,
    post_user_button,
    post_user_text,
)
from domain.rooms import KIND_CHAT, list_rooms
from infra.db import bind_test_tenant, new_memory_session_factory

ACCOUNT = 7
CHAT = "-1001234567890"
COMMAND_TOPIC = 5


class FakeTelegram:
    """记录每个 Bot API 调用；`fail` 里的方法名会返回 Telegram 的错误。"""

    def __init__(self):
        self.calls = []
        self.fail = {}
        self.next_id = 100
        self.next_topic = 900

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content or b"{}")
        self.calls.append((method, body))
        if method in self.fail:
            return httpx.Response(200, json={"ok": False, "description": self.fail[method]})
        if method == "sendMessage":
            self.next_id += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": self.next_id}})
        if method == "createForumTopic":
            self.next_topic += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_thread_id": self.next_topic}})
        return httpx.Response(200, json={"ok": True, "result": True})

    def of(self, method):
        return [b for m, b in self.calls if m == method]


class FakeDestination:
    id = 3
    config = {"chat_id": CHAT, "thread_id": COMMAND_TOPIC}


@pytest.fixture()
def factory(monkeypatch):
    f = new_memory_session_factory()
    monkeypatch.setattr(surface_module, "SessionFactory", f)
    return f


@pytest.fixture()
def tg():
    return FakeTelegram()


@pytest.fixture()
def surface(factory, tg, tmp_path, monkeypatch):
    monkeypatch.setattr(surface_module, "state_dir", lambda: tmp_path)
    s = TelegramSurface(BotConfig(ACCOUNT, 3), stop=threading.Event(), telegram_transport=httpx.MockTransport(tg))
    from app.bot.channels import TelegramChannel
    s.destination = FakeDestination()
    s.channel = TelegramChannel(bot_token="1:T", chat_id=CHAT, command_room=COMMAND_TOPIC,
                                transport=httpx.MockTransport(tg))
    return s


def _db(factory):
    return bind_test_tenant(factory(), ACCOUNT)


def test_what_you_say_in_the_command_topic_lands_in_the_shared_log(surface, factory):
    surface.ingest(Event("text", COMMAND_TOPIC, text="加一篇文献"))
    with _db(factory) as db:
        got = claim_pending(db, account_id=ACCOUNT)
        db.commit()
    assert [(m.kind, m.origin, m.room_id, m.body) for m in got] == [("text", "telegram", None, "加一篇文献")]


def test_unknown_topics_and_the_general_topic_are_ignored(surface, factory):
    surface.ingest(Event("text", 4242, text="别人的话题"))
    surface.ingest(Event("text", None, text="General 里的话"))
    with _db(factory) as db:
        assert claim_pending(db, account_id=ACCOUNT) == []


def test_a_linked_topic_maps_to_its_room(surface, factory):
    with _db(factory) as db:
        room = open_room(db, account_id=ACCOUNT, title="💬 文献", mirror=True)
        from domain.ai_control import link_room
        link_room(db, account_id=ACCOUNT, room_id=room.id, thread_id=901, destination_id=3)
        db.commit()
    surface.ingest(Event("text", 901, text="再问一个"))
    with _db(factory) as db:
        got = claim_pending(db, account_id=ACCOUNT)
    assert [(m.room_id, m.body) for m in got] == [(room.id, "再问一个")]


def test_agent_replies_and_desktop_words_are_mirrored_into_telegram_in_order(surface, factory, tg):
    with _db(factory) as db:
        post_user_text(db, account_id=ACCOUNT, room_id=None, text="桌面上说的", mirror=True)
        post_agent_message(db, account_id=ACCOUNT, room_id=None, text="好的，已处理", mirror=True)
        post_user_text(db, account_id=ACCOUNT, room_id=None, text="电报里说的", origin="telegram", mirror=True)
        db.commit()
    surface.sweep()
    sent = tg.of("sendMessage")
    assert [m["text"] for m in sent] == ["🖥 桌面上说的", "好的，已处理"]      # 电报里说的不回显
    assert all(m["message_thread_id"] == COMMAND_TOPIC for m in sent)
    surface.sweep()
    assert len(tg.of("sendMessage")) == 2                                      # 不重复发


def test_nothing_is_sent_for_an_account_without_telegram(surface, factory, tg):
    with _db(factory) as db:
        post_agent_message(db, account_id=ACCOUNT, room_id=None, text="只在桌面")   # mirror 默认 False
        db.commit()
    surface.sweep()
    assert tg.calls == []


def test_a_new_chat_gets_a_telegram_topic_that_is_recorded_for_rooms_rm(surface, factory, tg):
    with _db(factory) as db:
        room = open_room(db, account_id=ACCOUNT, title="💬 某篇文献", mirror=True)
        post_agent_message(db, account_id=ACCOUNT, room_id=room.id, text="欢迎", mirror=True)
        db.commit()
    surface.sweep()
    assert tg.of("createForumTopic") == []           # 还没绑聊文献会话 → 先不建话题，消息也先等着
    assert tg.of("sendMessage") == []
    with _db(factory) as db:
        bind_chat_thread(db, account_id=ACCOUNT, room_id=room.id, chat_thread_id=42)
        db.commit()
    surface.sweep()
    assert [b["name"] for b in tg.of("createForumTopic")] == ["💬 某篇文献"]
    assert [(m["text"], m["message_thread_id"]) for m in tg.of("sendMessage")] == [("欢迎", 901)]
    with _db(factory) as db:
        assert get_room(db, account_id=ACCOUNT, room_id=room.id).telegram_thread_id == 901
        recorded = list_rooms(db, ACCOUNT, owner_kind=KIND_CHAT)
    assert [(r.owner_id, r.destination_id, r.room_id) for r in recorded] == [(42, 3, 901)]


def test_long_text_is_split_and_buttons_go_on_the_last_part(surface, factory, tg):
    with _db(factory) as db:
        post_agent_message(db, account_id=ACCOUNT, room_id=None, text="甲" * 5000,
                           buttons=[[("确认", "ok:k")]], mirror=True)
        db.commit()
    surface.sweep()
    sent = tg.of("sendMessage")
    assert len(sent) == 2 and all(len(m["text"]) <= 3800 for m in sent)
    assert "reply_markup" not in sent[0] and "reply_markup" in sent[1]


def test_clicking_a_telegram_button_resolves_it_for_both_windows(surface, factory, tg):
    with _db(factory) as db:
        asked = post_agent_message(db, account_id=ACCOUNT, room_id=None, text="确认吗？",
                                   buttons=[[("确认", "ok:k")]], mirror=True)
        db.commit()
    surface.sweep()
    tg_message_id = 101
    event = Event("button", COMMAND_TOPIC, data="ok:k", ack=("cb1", CHAT, tg_message_id))
    surface.ingest(event)
    assert tg.of("answerCallbackQuery")[0]["text"] == "执行中"
    with _db(factory) as db:
        assert list_messages(db, account_id=ACCOUNT, room_id=None)[0].buttons_used is True
        assert [(m.kind, m.body) for m in claim_pending(db, account_id=ACCOUNT)] == [("button", "ok:k")]
    surface.ingest(event)                                          # 再点：已过期，不会执行第二次
    assert tg.of("answerCallbackQuery")[1]["text"] == "这个按钮已过期"
    assert asked.id


def test_a_desktop_click_removes_the_buttons_in_telegram(surface, factory, tg):
    with _db(factory) as db:
        asked = post_agent_message(db, account_id=ACCOUNT, room_id=None, text="确认吗？",
                                   buttons=[[("确认", "ok:k")]], mirror=True)
        db.commit()
    surface.sweep()
    with _db(factory) as db:
        post_user_button(db, account_id=ACCOUNT, room_id=None, data="ok:k", message_id=asked.id, mirror=True)
        db.commit()
    surface.sweep()
    assert tg.of("editMessageReplyMarkup") == [{"chat_id": CHAT, "message_id": 101,
                                                "reply_markup": {"inline_keyboard": []}}]
    assert "🖥 在桌面上点了一个按钮" in [m["text"] for m in tg.of("sendMessage")]
    surface.sweep()
    assert len(tg.of("editMessageReplyMarkup")) == 1               # 只摘一次


def test_when_the_chat_ends_the_topic_is_closed_after_its_last_message(surface, factory, tg):
    with _db(factory) as db:
        room = open_room(db, account_id=ACCOUNT, title="💬 文献", mirror=True)
        bind_chat_thread(db, account_id=ACCOUNT, room_id=room.id, chat_thread_id=42)
        post_agent_message(db, account_id=ACCOUNT, room_id=room.id, text="摘要已写入备注", mirror=True)
        close_room(db, account_id=ACCOUNT, room_id=room.id)
        db.commit()
    surface.sweep()
    assert [m["text"] for m in tg.of("sendMessage")] == ["摘要已写入备注"]
    assert tg.of("closeForumTopic") == [{"chat_id": CHAT, "message_thread_id": 901}]
    surface.sweep()
    assert len(tg.of("closeForumTopic")) == 1


def test_a_topic_deleted_by_hand_stops_the_mirroring_instead_of_failing_forever(surface, factory, tg):
    with _db(factory) as db:
        room = open_room(db, account_id=ACCOUNT, title="💬 文献", mirror=True)
        bind_chat_thread(db, account_id=ACCOUNT, room_id=room.id, chat_thread_id=42)
        db.commit()
    surface.sweep()                                                 # 建好话题 901
    with _db(factory) as db:
        post_agent_message(db, account_id=ACCOUNT, room_id=room.id, text="话题已被删", mirror=True)
        db.commit()
    tg.fail["sendMessage"] = "Bad Request: message thread not found"
    surface.sweep()
    with _db(factory) as db:
        assert get_room(db, account_id=ACCOUNT, room_id=room.id).telegram_state == "off"
        assert [m.body for m in list_messages(db, account_id=ACCOUNT, room_id=room.id)] == ["话题已被删"]  # 桌面保留


def test_a_flaky_telegram_keeps_order_and_gives_up_after_a_few_tries(surface, factory, tg):
    with _db(factory) as db:
        post_agent_message(db, account_id=ACCOUNT, room_id=None, text="第一条", mirror=True)
        post_agent_message(db, account_id=ACCOUNT, room_id=None, text="第二条", mirror=True)
        db.commit()
    tg.fail["sendMessage"] = "Too Many Requests"
    for _ in range(5):
        surface.sweep()
    assert [m["text"] for m in tg.of("sendMessage")] == ["第一条"] * 5     # 第一条没发出去，第二条就不抢先
    tg.fail.clear()
    surface.sweep()
    assert [m["text"] for m in tg.of("sendMessage")][-1] == "第二条"       # 第一条放弃后，后面的继续


# ── 整条链：两个窗口 + 一个 Agent ──────────────────────────────────────────

from app.bot import web_runner  # noqa: E402
from app.bot.config import MirrorTarget  # noqa: E402
from app.bot.web_runner import WebSession  # noqa: E402
from features.command_planner import Plan  # noqa: E402

TABLE = [
    {"name": "ls", "level": "read", "help": "", "params": {}},
    {"name": "chat", "level": "write", "help": "", "params": {}},
    {"name": "chatend", "level": "write", "help": "", "params": {}},
    {"name": "chattag", "level": "write", "help": "", "params": {}},
]


class FakeExe:
    def __init__(self, responses):
        self.responses, self.calls = responses, []

    def commands(self):
        return TABLE

    def call(self, cmd, params=None):
        self.calls.append((cmd, dict(params or {})))
        out = self.responses[cmd]
        return out.pop(0) if isinstance(out, list) else out


class Script:
    def __init__(self, *plans):
        self.plans = list(plans)

    def __call__(self, messages, commands):
        return self.plans.pop(0)


def _agent(factory, monkeypatch, tmp_path, exe, *plans):
    monkeypatch.setattr(web_runner, "SessionFactory", factory)
    from app.bot.channels import web as web_channel
    monkeypatch.setattr(web_channel, "SessionFactory", factory)
    monkeypatch.setattr("app.bot.memory.SessionFactory", factory)
    monkeypatch.setattr("app.bot.runner.state_dir", lambda: tmp_path)
    return WebSession(ACCOUNT, 30, api_base="x", stop=threading.Event(), exe=exe, planner=Script(*plans),
                      mirror_lookup=lambda: MirrorTarget(3, True))


def test_one_conversation_two_windows(surface, factory, tg, monkeypatch, tmp_path):
    exe = FakeExe({"chat": [
        {"result": {"title": "一篇文献", "thread_id": 42, "answer": "概述……", "role": "assistant"}},
        {"result": {"answer": "第二个回答", "role": "assistant"}},
    ]})
    agent = _agent(factory, monkeypatch, tmp_path, exe,
                   Plan(action="reply", say="你好"),
                   Plan(action="run", cmd="chat_start", params={"term": "某篇"}, say="开聊"))

    # 1. 在 Telegram 命令话题里说话 → 桌面记录里有，Agent 回复后 Telegram 里也有
    surface.ingest(Event("text", COMMAND_TOPIC, text="在吗"))
    agent.step()
    surface.sweep()
    assert [m["text"] for m in tg.of("sendMessage")] == ["你好"]          # 自己说的话不回显，只有回复
    with _db(factory) as db:
        log = [(m.direction, m.origin, m.body) for m in list_messages(db, account_id=ACCOUNT, room_id=None)]
    assert log == [("in", "telegram", "在吗"), ("out", "agent", "你好")]

    # 2. 在桌面说「聊聊某篇」→ 两边都开出对应的会话/话题
    with _db(factory) as db:
        post_user_text(db, account_id=ACCOUNT, room_id=None, text="聊聊某篇", mirror=True)
        db.commit()
    agent.step()
    surface.sweep()
    assert [b["name"] for b in tg.of("createForumTopic")] == ["💬 一篇文献"]
    with _db(factory) as db:
        from domain.ai_control import list_rooms as list_ai_rooms
        room = list_ai_rooms(db, account_id=ACCOUNT)[0]
        assert room.telegram_thread_id == 901 and room.chat_thread_id == 42
    texts = [(m["text"], m["message_thread_id"]) for m in tg.of("sendMessage")]
    assert ("🖥 聊聊某篇", COMMAND_TOPIC) in texts                       # 桌面上说的话回显到 Telegram
    assert ("概述……", 901) in texts                                      # 聊天内容在新话题里

    # 3. 在 Telegram 的新话题里追问 → 桌面那场会话里也出现，回答两边都有
    surface.ingest(Event("text", 901, text="再问一个"))
    agent.step()
    surface.sweep()
    with _db(factory) as db:
        mine = [(m.direction, m.origin, m.body) for m in list_messages(db, account_id=ACCOUNT, room_id=room.id)]
    assert mine[-2:] == [("in", "telegram", "再问一个"), ("out", "agent", "第二个回答")]
    assert ("第二个回答", 901) in [(m["text"], m["message_thread_id"]) for m in tg.of("sendMessage")]


def test_a_chat_handed_off_from_the_library_continues_in_telegram_on_the_same_thread(
        surface, factory, tg, monkeypatch, tmp_path):
    with _db(factory) as db:    # 文献库面板「转到 Telegram 继续聊」做的事：开会话 + 绑聊天会话 + 欢迎语
        room = open_room(db, account_id=ACCOUNT, title="💬 转过来的", mirror=True)
        bind_chat_thread(db, account_id=ACCOUNT, room_id=room.id, chat_thread_id=77)
        post_agent_message(db, account_id=ACCOUNT, room_id=room.id, text="已从文献库转到这里继续", mirror=True)
        db.commit()
    surface.sweep()                                                    # Telegram 自动建话题并发欢迎语
    assert [b["name"] for b in tg.of("createForumTopic")] == ["💬 转过来的"]
    exe = FakeExe({"chat": {"result": {"answer": "接着上文的回答", "role": "assistant"}}})
    agent = _agent(factory, monkeypatch, tmp_path, exe)                # 全新的 Agent，不认识这场聊天
    surface.ingest(Event("text", 901, text="那接着问"))
    agent.step()
    surface.sweep()
    assert exe.calls == [("chat", {"thread_id": 77, "text": "那接着问"})]   # 走的是原来那个聊天会话
    assert ("接着上文的回答", 901) in [(m["text"], m["message_thread_id"]) for m in tg.of("sendMessage")]


# ── 换机器人：消息位置（offset）是每个机器人自己的计数 ──────────────────────

def _connected(factory, tmp_path, monkeypatch, token, state):
    import json
    monkeypatch.setattr(surface_module, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(surface_module, "destination_credentials", lambda *a, **k: (FakeDestination(), token))
    if state is not None:
        (tmp_path / f"state_{ACCOUNT}.json").write_text(json.dumps(state))
    s = TelegramSurface(BotConfig(ACCOUNT, 3), stop=threading.Event())
    s.connect()
    return s, json.loads((tmp_path / f"state_{ACCOUNT}.json").read_text())


def test_same_bot_keeps_its_offset(factory, tmp_path, monkeypatch):
    s, saved = _connected(factory, tmp_path, monkeypatch, "111:AAA", {"offset": 500, "bot_id": "111"})
    assert s.channel.cursor == 500 and saved == {"offset": 500, "bot_id": "111"}


def test_a_different_bot_must_not_inherit_the_old_bots_offset(factory, tmp_path, monkeypatch):
    """回归：老机器人的 offset 是 713314961，新机器人的消息编号从很小的数开始，沿用的话新消息会被整批跳过。"""
    s, saved = _connected(factory, tmp_path, monkeypatch, "222:BBB", {"offset": 713314961, "bot_id": "111"})
    assert s.channel.cursor is None
    assert saved == {"offset": None, "bot_id": "222"}          # 已改记成新机器人，下次重启不会再当成新换的


def test_a_state_file_from_before_bot_ids_were_recorded_is_adopted_not_dropped(factory, tmp_path, monkeypatch):
    s, saved = _connected(factory, tmp_path, monkeypatch, "111:AAA", {"offset": 42})
    assert s.channel.cursor == 42 and saved == {"offset": 42, "bot_id": "111"}


def test_no_state_file_starts_from_scratch(factory, tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(surface_module, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(surface_module, "destination_credentials", lambda *a, **k: (FakeDestination(), "111:AAA"))
    s = TelegramSurface(BotConfig(ACCOUNT, 3), stop=threading.Event())
    s.connect()
    assert s.channel.cursor is None
    s.channel.cursor = 7
    s._save_offset()
    assert json.loads((tmp_path / f"state_{ACCOUNT}.json").read_text()) == {"offset": 7, "bot_id": "111"}
