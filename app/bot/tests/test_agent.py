# ruff: noqa: E501
"""Agent 全流程：假的命令表/执行器/规划器/Telegram，不碰网络和数据库。"""

import json

import pytest

from app.bot.agent import Agent, ChatMode
from app.bot.exe_client import ExeError
from features.command_planner import Plan, PlannerError

SENT_THREADS: list = []

TABLE = [
    {"name": "import", "level": "write", "help": "", "params": {"term": {"required": True, "help": ""}}},
    {"name": "ls", "level": "read", "help": "", "params": {"q": {"required": False, "help": ""}}},
    {"name": "purge", "level": "irreversible", "help": "", "params": {"confirm": {"required": False}}},
    {"name": "fulltext", "level": "write", "help": "", "params": {}},
    {"name": "job", "level": "read", "help": "", "params": {"id": {"required": True}}},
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
        if isinstance(out, list):
            out = out.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


class Script:
    """按顺序吐出规划结果，并记下每次看到的消息/命令名。"""

    def __init__(self, *plans):
        self.plans = list(plans)
        self.seen = []

    def __call__(self, messages, commands):
        self.seen.append(([m["content"] for m in messages], [c["name"] for c in commands]))
        return self.plans.pop(0)


def run(cmd, **params):
    return Plan(action="run", cmd=cmd, params=params, say=f"做 {cmd}")


def reply(text):
    return Plan(action="reply", say=text)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture()
def outbox():
    SENT_THREADS.clear()
    return []


def make(outbox, exe, planner, clock=None, **kw):
    return Agent(exe=exe, planner=planner,
                 send=lambda text, buttons=None, room=None: (outbox.append((text, buttons)),
                                                              SENT_THREADS.append(room)),
                 now=clock or Clock(), **kw)


def texts(outbox):
    return [t for t, _ in outbox]


def test_title_to_import_then_reply(outbox):
    exe = FakeExe({"import": {"result": {"items": [{"outcome": "created", "work_id": 7, "hit_count": 1}]}}})
    planner = Script(run("import", term="Some Paper"), reply("已加入：Some Paper"))
    agent = make(outbox, exe, planner)
    agent.on_text("Some Paper")
    assert exe.calls == [("import", {"term": "Some Paper"})]
    assert texts(outbox) == ["▶ 做 import", "已加入：Some Paper"]
    # 第二次规划看到了命令结果
    assert "[命令结果] import 成功" in planner.seen[1][0][-1]
    # 聊天命令和内部命令对规划器隐藏，虚拟 chat_start 可见
    names = planner.seen[0][1]
    assert "chat" not in names and "chatend" not in names and "chat_start" in names


def test_validation_error_is_fed_back_and_planner_retries(outbox):
    exe = FakeExe({"ls": [ExeError(422, '[{"loc":["q"]}]'), {"result": {"total": 2, "items": []}}]})
    planner = Script(run("ls", qq="x"), run("ls", q="x"), reply("找到 2 篇"))
    agent = make(outbox, exe, planner)
    agent.on_text("找 x")
    assert [c[1] for c in exe.calls] == [{"qq": "x"}, {"q": "x"}]
    assert "失败" in planner.seen[1][0][-1]
    assert texts(outbox)[-1] == "找到 2 篇"


def test_unknown_cmd_is_fed_back_not_executed(outbox):
    exe = FakeExe({})
    planner = Script(run("drop_database"), reply("抱歉我做不到"))
    make(outbox, exe, planner).on_text("x")
    assert exe.calls == []
    assert "没有叫 'drop_database' 的命令" in planner.seen[1][0][-1]


def test_irreversible_waits_for_confirm_and_sends_confirm_true(outbox):
    exe = FakeExe({"purge": {"result": {"purged": 3}}})
    planner = Script(run("purge", view="trash"), reply("已清空回收站"))
    agent = make(outbox, exe, planner)
    agent.on_text("清空回收站")
    assert exe.calls == []                                   # 没点确认之前绝不执行
    text, buttons = outbox[-1]
    assert "不可撤销" in text and buttons and len(buttons[0]) == 2
    ok_data = buttons[0][0][1]
    assert agent.on_callback(ok_data) == "执行中"
    assert exe.calls == [("purge", {"view": "trash", "confirm": True})]
    assert texts(outbox)[-1] == "已清空回收站"
    # 同一个按钮不能重复点
    assert agent.on_callback(ok_data) == "这个按钮已过期"
    assert len(exe.calls) == 1


def test_irreversible_cancel(outbox):
    exe = FakeExe({})
    agent = make(outbox, exe, Script(run("purge")))
    agent.on_text("清空")
    cancel = outbox[-1][1][0][1][1]
    agent.on_callback(cancel)
    assert exe.calls == [] and texts(outbox)[-1] == "已取消。"


def test_confirm_expires(outbox):
    clock = Clock()
    agent = make(outbox, FakeExe({}), Script(run("purge")), clock=clock)
    agent.on_text("清空")
    clock.t += 3600
    assert agent.on_callback(outbox[-1][1][0][0][1]) == "这个按钮已过期"


def test_step_limit_stops_a_runaway_planner(outbox):
    exe = FakeExe({"ls": {"result": {}}})
    planner = Script(*[run("ls") for _ in range(20)])
    make(outbox, exe, planner).on_text("x")
    assert len(exe.calls) == 6
    assert "步骤太多" in texts(outbox)[-1]


def test_planner_error_is_reported(outbox):
    def boom(messages, commands):
        raise PlannerError("没配 AI 连接")

    make(outbox, FakeExe({}), boom).on_text("x")
    assert "没配 AI 连接" in texts(outbox)[-1]


# ── 排队任务观察 ─────────────────────────────────────────────────────────────


def test_queued_job_is_watched_and_notifies_on_success(outbox):
    clock = Clock()
    exe = FakeExe({
        "fulltext": {"result": {"status": "queued", "job_ids": [11, 12]}, "job_id": None},
        "job": [{"result": {"status": "running", "counts": {}}},
                {"result": {"status": "succeeded", "counts": {"succeeded": 5}}},
                {"result": {"status": "succeeded", "counts": {"skipped": 2}}}],
    })
    agent = make(outbox, exe, Script(run("fulltext"), reply("已排队")), clock=clock)
    agent.on_text("取全文")
    assert [w.job_id for w in agent.watches] == [11, 12]
    agent.tick()                       # 第一次轮询：11 running，12 succeeded
    clock.t += 20
    agent.tick()
    assert any("任务 #12" in t and "完成" in t and "succeeded=5" in t for t in texts(outbox))
    assert any("任务 #11" in t and "skipped=2" in t for t in texts(outbox))
    assert agent.watches == []


def test_blocked_job_notifies_and_stops_watching(outbox):
    clock = Clock()
    exe = FakeExe({
        "fulltext": {"result": {"status": "queued"}, "job_id": 21},
        "job": [{"result": {"status": "blocked", "reason": "needs_human_sso", "counts": {}}}],
    })
    agent = make(outbox, exe, Script(run("fulltext"), reply("已排队")), clock=clock)
    agent.on_text("取全文")
    agent.tick()
    blocked = [t for t in texts(outbox) if "卡住了" in t]
    assert blocked and "SSO" in blocked[0] and "不会替你处理" in blocked[0]
    assert agent.watches == []                       # 通知后不再往下做
    clock.t += 100
    agent.tick()                                      # 不会再轮询/再通知
    assert len([t for t in texts(outbox) if "卡住了" in t]) == 1


def test_finished_sync_job_is_not_watched(outbox):
    exe = FakeExe({"import": {"result": {"status": "succeeded"}, "job_id": 5}})
    agent = make(outbox, exe, Script(run("import", term="1"), reply("好")))
    agent.on_text("1")
    assert agent.watches == []


# ── 聊天通道 ─────────────────────────────────────────────────────────────────


CHAT_EXE = {
    "chat": [
        {"result": {"thread_id": 3, "title": "Baicalin", "role": "assistant", "answer": "概述",
                    "citations": [{"page": 2}, {"page": 1}]}},
        {"result": {"thread_id": 3, "title": "Baicalin", "role": "assistant", "answer": "机制是…",
                    "citations": []}},
    ],
    "chatend": {"result": {"thread_id": 3, "title": "Baicalin", "summary": "讨论了机制",
                           "suggested_tags": ["apoptosis"], "note_written": True}},
    "chattag": {"result": {"title": "Baicalin", "tags": ["apoptosis"]}},
}


def test_chat_mode_bypasses_planner_until_end_then_tags(outbox):
    exe = FakeExe(json.loads(json.dumps(CHAT_EXE)))
    planner = Script(run("chat_start", term="Baicalin", question="讲讲"))
    agent = make(outbox, exe, planner)
    agent.on_text("聊聊 Baicalin 那篇")
    assert agent.chat and agent.chat.thread_id == 3
    assert exe.calls[0] == ("chat", {"term": "Baicalin", "text": "讲讲"})
    assert "已进入聊天" in texts(outbox)[1] and "引用页码：1, 2" in texts(outbox)[2]

    agent.on_text("机制是什么？")                      # 不再过规划器（Script 已耗尽，过了会 IndexError）
    assert exe.calls[1] == ("chat", {"thread_id": 3, "text": "机制是什么？"})
    assert texts(outbox)[-1] == "机制是…"

    agent.on_text("聊完了")
    assert agent.chat is None
    assert exe.calls[2] == ("chatend", {"thread_id": 3})
    final, buttons = outbox[-1]
    assert "讨论了机制" in final and "已写入这篇文献的备注" in final and "apoptosis" in final
    agent.on_callback(buttons[0][0][1])
    assert exe.calls[3] == ("chattag", {"thread_id": 3, "name": ["apoptosis"]})
    assert "已给《Baicalin》打上" in texts(outbox)[-1]


def test_chat_auto_closes_on_idle_tick_and_summary_is_written(outbox):
    clock = Clock()
    exe = FakeExe(json.loads(json.dumps(CHAT_EXE)))
    agent = make(outbox, exe, Script(run("chat_start", term="B")), clock=clock, idle_minutes=30)
    agent.on_text("聊聊 B")
    clock.t += 31 * 60
    agent.tick()
    assert agent.chat is None
    assert exe.calls[-1][0] == "chatend"
    assert "已自动结束" in texts(outbox)[-1]


def test_message_after_idle_expiry_is_a_normal_command(outbox):
    clock = Clock()
    exe = FakeExe({**json.loads(json.dumps(CHAT_EXE)), "ls": {"result": {"total": 0}}})
    planner = Script(run("chat_start", term="B"), run("ls", q="x"), reply("没有"))
    agent = make(outbox, exe, planner, clock=clock, idle_minutes=30)
    agent.on_text("聊聊 B")
    clock.t += 31 * 60
    agent.on_text("找 x")                 # 没有先 tick：这句话本身触发过期收尾，然后按普通命令处理
    names = [c[0] for c in exe.calls]
    assert names == ["chat", "chatend", "ls"]


def test_chat_start_failure_is_fed_back(outbox):
    exe = FakeExe({"chat": ExeError(400, "命中了 3 篇")})
    planner = Script(run("chat_start", term="x"), reply("你说的是哪一篇？"))
    agent = make(outbox, exe, planner)
    agent.on_text("聊聊 x")
    assert agent.chat is None
    assert "命中了 3 篇" in planner.seen[1][0][-1]
    assert texts(outbox)[-1] == "你说的是哪一篇？"


def test_restored_chat_mode_continues(outbox):
    exe = FakeExe(json.loads(json.dumps(CHAT_EXE)))
    clock = Clock()
    agent = make(outbox, exe, Script(), clock=clock, chat=ChatMode(3, "Baicalin", clock.t))
    agent.on_text("接着聊")
    assert exe.calls == [("chat", {"thread_id": 3, "text": "接着聊"})]


def test_end_chat_with_no_substance_gives_no_tag_buttons(outbox):
    exe = FakeExe({"chatend": {"result": {"summary": "没有实质讨论", "suggested_tags": [], "note_written": False}}})
    agent = make(outbox, exe, Script(), chat=ChatMode(9, "T", 1000.0))
    agent.on_text("/end")
    text, buttons = outbox[-1]
    assert buttons is None and "没写备注" in text


def test_help_and_empty(outbox):
    agent = make(outbox, FakeExe({}), Script())
    agent.on_text("   ")
    agent.on_text("/start")
    assert len(outbox) == 1 and "口语" in outbox[0][0]


def test_long_answers_are_split_under_telegram_limit(outbox):
    exe = FakeExe({})
    agent = make(outbox, exe, Script(reply("段落\n" * 2000)))
    agent.on_text("x")
    assert len(outbox) > 1 and all(len(t) <= 3800 for t, _ in outbox)


def test_planner_cannot_smuggle_confirm_past_the_button(outbox):
    exe = FakeExe({"purge": {"result": {}}})
    agent = make(outbox, exe, Script(run("purge", view="trash", confirm=True)))
    agent.on_text("清空回收站")
    assert exe.calls == []                                   # 规划器自己带 confirm 也照样要等按钮
    assert '"confirm"' not in outbox[-1][0]                  # 展示给用户的参数里没有它


def test_succeeded_job_with_awaiting_points_to_sso_and_stops(outbox):
    clock = Clock()
    exe = FakeExe({
        "fulltext": {"result": {"status": "queued"}, "job_id": 31},
        "job": [{"result": {"status": "succeeded", "counts": {"total": 3, "done": 1, "awaiting": 2}}}],
    })
    agent = make(outbox, exe, Script(run("fulltext"), reply("已排队")), clock=clock)
    agent.on_text("取全文")
    agent.tick()
    done = [t for t in texts(outbox) if "任务 #31" in t][0]
    assert "完成" in done and "2 篇在等浏览器扩展" in done and "不往下做了" in done
    assert agent.watches == []


# ── 话题模式：每场聊文献自动开一个话题、聊完关掉 ────────────────────────────


def topic_agent(outbox, exe, planner, clock=None, **kw):
    made, closed = [], []

    def open_room(name):
        made.append(name)
        return 100 + len(made)

    agent = make(outbox, exe, planner, clock=clock, command_room=7, open_room=open_room,
                 close_room=closed.append, **kw)
    return agent, made, closed


def test_topic_mode_each_chat_gets_its_own_topic_and_closes_when_done(outbox):
    exe = FakeExe(json.loads(json.dumps(CHAT_EXE)))
    agent, made, closed = topic_agent(outbox, exe, Script(run("chat_start", term="Baicalin", question="讲讲")))
    agent.on_text("聊聊 Baicalin", room=7)
    assert made == ["💬 Baicalin"] and set(agent.chats) == {101}
    pairs = list(zip(texts(outbox), SENT_THREADS, strict=True))
    assert any("已在新话题里开聊" in t and th == 7 for t, th in pairs)       # 命令话题里只留一句
    assert any("概述" in t and th == 101 for t, th in pairs)                  # 回答在新话题里

    agent.on_text("机制是什么？", room=101)                                  # 新话题里的话直接是聊天
    assert exe.calls[1] == ("chat", {"thread_id": 3, "text": "机制是什么？"})
    assert SENT_THREADS[-1] == 101

    agent.on_text("聊完了", room=101)
    assert closed == [101] and agent.chats == {}
    pairs = list(zip(texts(outbox), SENT_THREADS, strict=True))
    assert any("聊天结束" in t and th == 101 for t, th in pairs)
    assert any("已结束，摘要已写入备注" in t and th == 7 for t, th in pairs)    # 命令话题收到完成提示


def test_topic_mode_ignores_other_topics_and_old_chat_topics(outbox):
    exe = FakeExe({})
    planner = Script(run("ls"))
    agent, _made, _closed = topic_agent(outbox, exe, planner)
    agent.on_text("hi", room=2)            # 推送话题
    agent.on_text("hi", room=None)         # General
    agent.on_text("hi", room=999)          # 不认识的话题
    assert exe.calls == [] and outbox == [] and len(planner.plans) == 1


def test_topic_mode_two_chats_in_parallel_do_not_mix(outbox):
    chat = lambda title, tid: {"result": {"thread_id": tid, "title": title, "role": "assistant",  # noqa: E731
                                          "answer": f"答:{title}", "citations": []}}
    exe = FakeExe({"chat": [chat("A", 1), chat("B", 2), chat("A", 1)]})
    agent, made, _closed = topic_agent(outbox, exe, Script(run("chat_start", term="A"), run("chat_start", term="B")))
    agent.on_text("聊聊 A", room=7)
    agent.on_text("聊聊 B", room=7)
    assert set(agent.chats) == {101, 102}
    agent.on_text("问 A", room=101)
    assert exe.calls[-1] == ("chat", {"thread_id": 1, "text": "问 A"})


def test_topic_mode_idle_chat_is_closed_with_summary_in_its_topic(outbox):
    clock = Clock()
    exe = FakeExe(json.loads(json.dumps(CHAT_EXE)))
    agent, _made, closed = topic_agent(outbox, exe, Script(run("chat_start", term="B")), clock=clock,
                                       idle_minutes=30)
    agent.on_text("聊聊 B", room=7)
    clock.t += 31 * 60
    agent.tick()
    assert closed == [101] and agent.chats == {}
    pairs = list(zip(texts(outbox), SENT_THREADS, strict=True))
    assert any("已自动结束" in t and th == 101 for t, th in pairs)


def test_topic_creation_failure_is_fed_back_to_planner(outbox):
    exe = FakeExe({"chat": {"result": {"thread_id": 3, "title": "T", "role": "assistant",
                                       "answer": "x", "citations": []}}})

    def boom(name):
        raise RuntimeError("没有管理话题的权限")

    planner = Script(run("chat_start", term="T"), reply("建不了话题，请给 bot 管理话题的权限"))
    agent = make(outbox, exe, planner, command_room=7, open_room=boom)
    agent.on_text("聊聊 T", room=7)
    assert agent.chats == {} and "没有管理话题的权限" in planner.seen[1][0][-1]


def test_tag_button_from_a_closed_chat_topic_still_works(outbox):
    exe = FakeExe(json.loads(json.dumps(CHAT_EXE)))
    agent, _made, _closed = topic_agent(outbox, exe, Script(run("chat_start", term="B")))
    agent.on_text("聊聊 B", room=7)
    agent.on_text("聊完了", room=101)
    buttons = [b for _t, b in outbox if b][-1]
    assert agent.on_callback(buttons[0][0][1], room=101) == "已打标签"
    assert SENT_THREADS[-1] == 101


def test_topic_mode_records_the_topic_so_it_can_be_deleted_later(outbox):
    exe = FakeExe({**json.loads(json.dumps(CHAT_EXE)), "chatroom": {"result": {}}})
    agent, _made, _closed = topic_agent(outbox, exe, Script(run("chat_start", term="Baicalin", question="讲讲")),
                                        room_destination=66)
    agent.on_text("聊聊 Baicalin", room=7)
    assert ("chatroom", {"thread_id": 3, "room": 101, "destination": 66}) in exe.calls


def test_topic_mode_still_chats_when_recording_the_topic_fails(outbox):
    exe = FakeExe({**json.loads(json.dumps(CHAT_EXE)), "chatroom": ExeError(500, "boom")})
    agent, _made, _closed = topic_agent(outbox, exe, Script(run("chat_start", term="Baicalin", question="讲讲")),
                                        room_destination=66)
    agent.on_text("聊聊 Baicalin", room=7)
    assert set(agent.chats) == {101} and any("概述" in t for t in texts(outbox))


def test_topic_mode_announcement_carries_a_link_when_the_platform_has_one(outbox):
    exe = FakeExe(json.loads(json.dumps(CHAT_EXE)))
    agent, _made, _closed = topic_agent(outbox, exe, Script(run("chat_start", term="Baicalin", question="讲讲")),
                                        room_link=lambda room: f"https://t.me/c/1/{room}")
    agent.on_text("聊聊 Baicalin", room=7)
    announce = [t for t in texts(outbox) if "已在新话题里开聊" in t][0]
    assert "https://t.me/c/1/101" in announce


def test_topic_mode_announcement_points_to_the_topic_list_without_a_link(outbox):
    exe = FakeExe(json.loads(json.dumps(CHAT_EXE)))
    agent, _made, _closed = topic_agent(outbox, exe, Script(run("chat_start", term="Baicalin", question="讲讲")))
    agent.on_text("聊聊 Baicalin", room=7)
    assert "话题列表" in [t for t in texts(outbox) if "已在新话题里开聊" in t][0]


# ── 命令结果喂给 AI 的形状：按条数截、不按字符砍；告诉 AI 还有多少 ─────────────────

from app.bot.agent import RESULT_BUDGET, shape_result  # noqa: E402


def _ls_result(n, *, page=1, total=None):
    return {"library_id": 1, "total": total or n, "page": page, "limit": 50, "items": [
        {"id": i, "title": f"文献标题 {i} " + "很长的标题" * 6, "year": 2020 + i % 5,
         "authors": [{"family": f"Fam{i}", "given": "Alpha", "literal": None}] * 6,
         "container_title": "Journal of Things", "tags": ["a", "b"], "dirs": ["intent/阿尔茨海默"], "attachments": 1}
        for i in range(1, n + 1)]}


def test_authors_are_compacted_and_empty_fields_dropped_for_the_ai_view():
    out = json.loads(shape_result("ls", _ls_result(1)))
    item = out["items"][0]
    assert item["authors"] == "Fam1 A, Fam1 A, Fam1 A 等6人" and "container_title" in item
    assert "literal" not in json.dumps(out)


def test_twenty_one_items_all_reach_the_ai_now():
    out = json.loads(shape_result("ls", _ls_result(21)))          # 以前 3500 字符就砍了，21 条只剩几条
    assert [i["id"] for i in out["items"]] == list(range(1, 22)) and "_note" not in out


def test_too_long_lists_are_cut_by_item_and_the_ai_is_told_how_to_get_the_rest():
    out = json.loads(shape_result("ls", _ls_result(200, total=200), budget=3000))
    assert out["_shown"] == len(out["items"]) < 200 and out["_total"] == 200
    assert "page=2" in out["_note"] and "不要把没看到的当成不存在" in out["_note"]
    assert len(json.dumps(out, ensure_ascii=False)) <= 3300


def test_plain_lists_and_big_strings_say_what_was_cut():
    out = json.loads(shape_result("intents", [{"name": f"意图{i}", "question": "x" * 200} for i in range(100)], budget=2000))
    assert out["_total"] == 100 and out["_shown"] < 100 and "page=" not in out["_note"]
    text = shape_result("x", {"blob": "y" * 50000}, budget=1000)
    assert "结果太长" in text and len(text) < 1200


def test_the_budget_is_a_real_improvement_over_the_old_cap():
    assert RESULT_BUDGET > 3500


def test_the_planner_sees_the_full_list_in_the_next_turn(outbox):
    exe = FakeExe({"ls": {"result": _ls_result(21)}})
    script = Script(run("ls"), reply("21 条都在"))
    agent = make(outbox, exe, script)
    agent.on_text("列出这个意图里的文献")
    fed = script.seen[1][0][-1]
    assert fed.startswith("[命令结果] ls 成功") and '"id": 21' in fed and "_note" not in fed


# ── 对话记忆：不再只记 3 轮；到上限一半自动压缩 ──────────────────────────────

from app.bot.agent import KEEP_RECENT_TURNS  # noqa: E402
from app.bot.memory import ListMemory  # noqa: E402


def _talk(agent, script, n, text="问题"):
    for i in range(n):
        script.plans.append(reply(f"回答{i}"))
        agent.on_text(f"{text}{i}")


def test_the_planner_still_sees_the_first_turn_many_turns_later(outbox):
    script = Script()
    agent = make(outbox, FakeExe(), script)
    _talk(agent, script, 12)
    script.plans.append(reply("记得"))
    agent.on_text("最开始我问了什么？")
    seen = script.seen[-1][0]
    assert "问题0" in seen and "回答0" in "".join(seen)               # 以前只带最近 3 轮


def test_memory_compacts_at_half_the_limit_and_keeps_recent_turns_verbatim(outbox):
    calls = []

    def summarizer(prior, text):
        calls.append((prior, text))
        return f"摘要#{len(calls)}"

    script = Script()
    agent = make(outbox, FakeExe(), script, summarizer=summarizer, context_limit=600)
    _talk(agent, script, 30, text="一个比较长的问题内容内容内容")
    assert calls, "应该压缩过"
    assert agent.memory.summary == f"摘要#{len(calls)}" and len(agent.memory.turns) < 30
    assert agent._memory_chars() <= 600 // 2 + 60                     # 总量被压住在一半附近
    assert calls[0][0] == "" and "一个比较长的问题" in calls[0][1]          # 第一次压缩没有旧摘要
    if len(calls) > 1:
        assert calls[1][0] == "摘要#1"                                     # 之后的把旧摘要一起合并
    script.plans.append(reply("好"))
    agent.on_text("继续")
    seen = script.seen[-1][0]
    assert any(x.startswith("[对话摘要]") for x in seen) and f"摘要#{len(calls)}" in "".join(seen)
    assert "一个比较长的问题内容内容内容29" in seen                          # 最近的几轮是原文


def test_failing_summarizer_falls_back_to_a_mechanical_summary(outbox):
    def boom(prior, text):
        raise PlannerError("没网")

    script = Script()
    agent = make(outbox, FakeExe(), script, summarizer=boom, context_limit=500)
    _talk(agent, script, 20, text="很长很长很长的问题内容")
    assert agent.memory.summary.startswith("- 用户：") and len(agent.memory.summary) <= 3000
    assert len(agent.memory.turns) < 20 and len(agent.memory.turns) >= KEEP_RECENT_TURNS


def test_short_conversations_are_never_compacted(outbox):
    memory = ListMemory()
    script = Script()
    agent = make(outbox, FakeExe(), script, memory=memory, summarizer=lambda *a: "不该被调用")
    _talk(agent, script, 5)
    assert memory.summary == "" and len(memory.turns) == 5
