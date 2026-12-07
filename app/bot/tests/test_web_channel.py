"""桌面「AI 控制」通道：收发箱 ↔ Agent 的整条链，用内存库 + 假 exe + 脚本规划器。"""


import threading

import pytest

from app.bot import web_runner
from app.bot.channels import web as web_channel
from app.bot.web_runner import WebSession, _fail_pending, run_web_dispatcher
from domain.accounts.models import Account
from domain.ai_control import (
    accounts_with_pending,
    list_messages,
    list_rooms,
    post_user_button,
    post_user_text,
)
from features.command_planner import Plan
from infra.db import bind_test_tenant, new_file_session_factory, new_memory_session_factory

ACCOUNT = 7

TABLE = [
    {"name": "ls", "level": "read", "help": "", "params": {}},
    {"name": "purge", "level": "irreversible", "help": "", "params": {"confirm": {"required": False}}},
    {"name": "chat", "level": "write", "help": "", "params": {}},
    {"name": "chatend", "level": "write", "help": "", "params": {}},
    {"name": "chattag", "level": "write", "help": "", "params": {}},
]


class FakeExe:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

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


@pytest.fixture()
def file_factory(monkeypatch, tmp_path):
    """并发测试用文件库：每个线程自己的连接（内存库全线程共用一个连接，结果不可信）。"""
    f = new_file_session_factory(str(tmp_path / "concurrent.sqlite3"))
    monkeypatch.setattr(web_channel, "SessionFactory", f)
    monkeypatch.setattr(web_runner, "SessionFactory", f)
    monkeypatch.setattr("app.bot.memory.SessionFactory", f)
    return f


@pytest.fixture()
def factory(monkeypatch):
    f = new_memory_session_factory()
    monkeypatch.setattr(web_channel, "SessionFactory", f)
    monkeypatch.setattr(web_runner, "SessionFactory", f)
    monkeypatch.setattr("app.bot.memory.SessionFactory", f)     # 对话记忆也落在同一个测试库
    return f


def _session(factory, exe, *plans, idle=30):
    return WebSession(ACCOUNT, idle, api_base="http://x", stop=threading.Event(), exe=exe,
                      planner=Script(*plans))


def _say(factory, text, room=None):
    with factory() as db:
        bind_test_tenant(db, ACCOUNT)
        post_user_text(db, account_id=ACCOUNT, room_id=room, text=text)
        db.commit()


def _bodies(factory, room=None):
    with factory() as db:
        bind_test_tenant(db, ACCOUNT)
        return [(m.direction, m.body) for m in list_messages(db, account_id=ACCOUNT, room_id=room)]


def test_a_typed_command_gets_a_reply_in_the_inbox(factory, tmp_path, monkeypatch):
    monkeypatch.setattr("app.bot.runner.state_dir", lambda: tmp_path)
    session = _session(factory, FakeExe(), Plan(action="reply", say="你好，我在"))
    _say(factory, "在吗")
    session.step()
    assert _bodies(factory) == [("in", "在吗"), ("out", "你好，我在")]
    with factory() as db:
        bind_test_tenant(db, ACCOUNT)
        assert accounts_with_pending(db) == []      # 已取走，不会重复处理


def test_irreversible_asks_with_buttons_and_runs_after_the_click(factory, tmp_path, monkeypatch):
    monkeypatch.setattr("app.bot.runner.state_dir", lambda: tmp_path)
    exe = FakeExe({"purge": {"result": {"purged": 1}}})
    session = _session(
        factory, exe,
        Plan(action="run", cmd="purge", params={}, say="清空回收站"),
        Plan(action="reply", say="清完了"),
    )
    _say(factory, "清空回收站")
    session.step()
    with factory() as db:
        bind_test_tenant(db, ACCOUNT)
        asked = [m for m in list_messages(db, account_id=ACCOUNT, room_id=None) if m.buttons][0]
        assert exe.calls == []                        # 点确认之前什么都没执行
        ok = asked.buttons[0][0][1]
        post_user_button(db, account_id=ACCOUNT, room_id=None, data=ok, message_id=asked.id)
        db.commit()
    session.step()
    assert exe.calls == [("purge", {"confirm": True})]
    assert _bodies(factory)[-1] == ("out", "清完了")


def test_chat_opens_a_room_tab_and_the_conversation_lives_there(factory, tmp_path, monkeypatch):
    monkeypatch.setattr("app.bot.runner.state_dir", lambda: tmp_path)
    exe = FakeExe({"chat": [
        {"result": {"title": "一篇文献", "thread_id": 5, "answer": "概述……", "role": "assistant"}},
        {"result": {"answer": "第二个回答", "role": "assistant"}},
    ], "chatend": {"result": {"summary": "摘要"}}, "chattag": {"result": {"proposals": []}}})
    session = _session(factory, exe, Plan(action="run", cmd="chat_start",
                                          params={"term": "某篇"}, say="开聊"))
    _say(factory, "聊聊某篇")
    session.step()
    with factory() as db:
        bind_test_tenant(db, ACCOUNT)
        rooms = list_rooms(db, account_id=ACCOUNT)
        assert [r.title for r in rooms] == ["💬 一篇文献"]
        room = rooms[0].id
    # 命令栏里留了跳转链接，聊天内容在新房间里
    assert any(f"/ai?room={room}" in body for _d, body in _bodies(factory))
    assert [b for d, b in _bodies(factory, room) if d == "out"][-1] == "概述……"
    # 房间里继续问，不再过规划器
    _say(factory, "再问一个", room=room)
    session.step()
    assert _bodies(factory, room)[-1] == ("out", "第二个回答")
    assert not [c for c in exe.calls if c[0] == "chatroom"]    # 桌面会话不往 Telegram 的 rooms 表登记


def test_state_files_of_web_and_telegram_do_not_collide(factory, tmp_path, monkeypatch):
    monkeypatch.setattr("app.bot.runner.state_dir", lambda: tmp_path)
    session = _session(factory, FakeExe(), Plan(action="reply", say="x"))
    assert session._state_path.name == f"web_state_{ACCOUNT}.json"


def test_failing_to_start_answers_instead_of_retrying_forever(factory, monkeypatch):
    _say(factory, "在吗")
    _fail_pending(ACCOUNT, "没令牌")
    assert _bodies(factory) == [("in", "在吗"), ("out", "⚠️ 没令牌")]
    with factory() as db:
        bind_test_tenant(db, ACCOUNT)
        assert accounts_with_pending(db) == []


def test_dispatcher_survives_a_session_that_cannot_start(factory, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("API 不通")

    monkeypatch.setattr(web_runner, "WebSession", boom)
    with factory() as db:                    # 分库时调度线程按账号表挨个问，账号得真的存在
        db.add(Account(id=ACCOUNT, username="u7", email="u7@example.org", password_hash="x"))
        db.commit()
    _say(factory, "在吗")
    stop = threading.Event()
    thread = threading.Thread(target=run_web_dispatcher, args=(stop,), kwargs={"api_base": "http://x"})
    thread.start()
    for _ in range(50):
        if len(_bodies(factory)) == 2:
            break
        stop.wait(0.1)
    stop.set()
    thread.join(5)
    assert _bodies(factory)[-1][1].startswith("⚠️ AI 控制后台没能启动：API 不通")


def test_memory_survives_a_restart_and_both_windows_share_it(factory, monkeypatch, tmp_path):
    """闲置回收/重启后重新建 Agent，之前的对话还在上下文里（以前只在进程内存里，一回收就忘）。"""
    monkeypatch.setattr("app.bot.runner.state_dir", lambda: tmp_path)
    first = _session(factory, FakeExe(), Plan(action="reply", say="好的，记下了：我关注阿尔茨海默"))
    _say(factory, "我关注阿尔茨海默")
    first.step()
    seen = []

    def planner(messages, commands):
        seen.append([m["content"] for m in messages])
        return Plan(action="reply", say="是阿尔茨海默")

    again = _session(factory, FakeExe())
    again.agent.planner = planner
    _say(factory, "我关注什么来着")
    again.step()
    assert "我关注阿尔茨海默" in seen[0] and any("记下了" in c for c in seen[0])


def test_saying_change_topic_cuts_the_directory_and_cards_get_written(factory, monkeypatch, tmp_path):
    from domain.ai_control import list_segments
    from features.command_planner import SegmentCard
    monkeypatch.setattr("app.bot.runner.state_dir", lambda: tmp_path)
    session = _session(factory, FakeExe(), Plan(action="reply", say="好的"))
    monkeypatch.setattr(session, "_describer",
                        lambda: (lambda dialogue: SegmentCard(title="认知韧性", summary="聊了结论", tags=["AD"])))
    _say(factory, "聊聊认知韧性")
    session.step()
    _say(factory, "换个话题")
    session.step()
    session.step()                                             # 没有新消息：不重复切
    with factory() as db:
        bind_test_tenant(db, ACCOUNT)
        segments, total = list_segments(db, account_id=ACCOUNT)
    assert total == 1 and segments[0].title == "认知韧性" and segments[0].tags == ["AD"]
    assert any("换个话题" in body for _d, body in _bodies(factory))


# ── 并行：一个回答没生成完，别处照常处理 ──────────────────────────────────


def _wait(predicate, seconds=5.0):
    import time
    end = time.time() + seconds
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_lanes_keep_order_within_a_room_and_run_rooms_in_parallel():
    from concurrent.futures import ThreadPoolExecutor

    from app.bot.web_runner import Lanes
    release, done = threading.Event(), []

    def run(item):
        if item == "slow":
            release.wait(5)
        done.append(item)

    with ThreadPoolExecutor(max_workers=4) as pool:
        lanes = Lanes(pool, run)
        lanes.submit(1, "slow")
        lanes.submit(1, "after-slow")          # 同一会话：必须排在 slow 后面
        lanes.submit(2, "other-room")
        lanes.submit(None, "command")
        assert _wait(lambda: {"other-room", "command"} <= set(done))
        assert "slow" not in done and "after-slow" not in done and lanes.active() == {1}
        release.set()
        assert _wait(lambda: not lanes.active())
    assert done.index("slow") < done.index("after-slow")


def test_a_slow_paper_chat_does_not_block_the_command_bar(file_factory, monkeypatch, tmp_path):
    factory = file_factory
    from concurrent.futures import ThreadPoolExecutor

    from domain.ai_control import bind_chat_thread, open_room
    monkeypatch.setattr("app.bot.runner.state_dir", lambda: tmp_path)
    release = threading.Event()

    class SlowChatExe(FakeExe):
        def call(self, cmd, params=None):
            if cmd == "chat":
                release.wait(5)
                return {"result": {"answer": "慢吞吞的回答", "role": "assistant", "citations": []}}
            return super().call(cmd, params)

    with factory() as db:
        bind_test_tenant(db, ACCOUNT)
        room = open_room(db, account_id=ACCOUNT, title="聊文献")
        bind_chat_thread(db, account_id=ACCOUNT, room_id=room.id, chat_thread_id=7)
        db.commit()
    with ThreadPoolExecutor(max_workers=4) as pool:
        session = WebSession(ACCOUNT, 30, api_base="http://x", stop=threading.Event(), exe=SlowChatExe(),
                             planner=Script(Plan(action="reply", say="命令栏秒回")), executor=pool)
        _say(factory, "问论文", room=room.id)
        session.step()                                              # 立即返回，不等回答
        _say(factory, "查一下任务")
        session.step()
        assert _wait(lambda: any("命令栏秒回" in b for _d, b in _bodies(factory)))
        assert not any("慢吞吞" in b for _d, b in _bodies(factory, room.id))
        assert not session.idle_for_eviction()
        release.set()
        assert _wait(lambda: any("慢吞吞" in b for _d, b in _bodies(factory, room.id)))
        assert _wait(lambda: not session.lanes.active())
