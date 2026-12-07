"""`/ai`：登录门槛、收发、按钮、会话归属。机器人那一侧另见 app/bot/tests/test_web_channel.py。"""


from app.shell.deps import db as db_dependency
from domain.accounts import AccountNotFound, get_account
from domain.ai_control import (
    bind_chat_thread,
    claim_pending,
    list_segments,
    open_room,
    post_agent_message,
    post_memory_summary,
    post_memory_turn,
    post_topic_break,
    post_user_text,
    set_segment_card,
)
from domain.chat_threads import create_thread
from domain.libraries import default_library_for_account
from domain.works import create_work, soft_delete_work
from infra.db import bind_test_tenant

PASSWORD = "correct-horse-battery-staple"


def _register(client, name):
    client.cookies.clear()
    response = client.post("/register", data={"username": name, "email": f"{name}@example.org",
                                              "password": PASSWORD, "confirm_password": PASSWORD})
    assert response.status_code in (200, 302, 303), response.text


def _db(client):
    """测试里直接拿一个落在同一个内存库上的 Session，扮演机器人那一侧。"""
    return bind_test_tenant(next(client.app.dependency_overrides[db_dependency]()))


def _account_id(client, name="alice"):
    """按用户名找账号 id（走 domain.accounts 的公开接口；页面层测试不碰 models/sqlalchemy）。"""
    session = _db(client)
    for candidate in range(1, 20):
        try:
            if get_account(session, candidate).username == name:
                return candidate
        except AccountNotFound:
            continue
    raise AssertionError(f"找不到账号 {name}")


def test_anonymous_is_sent_to_login_and_apis_say_401(client):
    assert client.get("/ai", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/ai/poll").status_code == 401
    assert client.post("/ai/send", data={"text": "x"}).status_code == 401
    assert client.post("/ai/button", data={"data": "ok:k", "message_id": 1}).status_code == 401
    assert client.post("/ai/rooms/1/delete").status_code == 401
    assert client.get("/ai/history?before=1").status_code == 401
    assert client.get("/ai/segments").status_code == 401
    assert client.get("/ai/segments/1").status_code == 401
    assert client.get("/ai/rooms/1/paper").status_code == 401


def test_page_renders_and_is_in_the_nav(client):
    _register(client, "alice")
    page = client.get("/ai")
    assert page.status_code == 200
    assert "AI 控制" in page.text and 'id="aic"' in page.text


def test_send_goes_to_the_inbox_and_poll_shows_both_sides(client):
    _register(client, "alice")
    assert client.post("/ai/send", data={"text": "  在吗  "}).status_code == 200
    session = _db(client)
    account = _account_id(client)
    events = claim_pending(session, account_id=account)
    session.commit()
    assert [(e.kind, e.body) for e in events] == [("text", "在吗")]
    post_agent_message(session, account_id=account, room_id=None, text="在", buttons=[[("好", "ok:k")]])
    session.commit()
    body = client.get("/ai/poll").json()
    assert [(m["direction"], m["body"]) for m in body["messages"]] == [("in", "在吗"), ("out", "在")]
    assert body["messages"][1]["buttons"] == [[["好", "ok:k"]]]
    # 游标：只给新的
    cursor = body["messages"][-1]["id"]
    assert client.get(f"/ai/poll?after={cursor}").json()["messages"] == []


def test_empty_message_is_a_400(client):
    _register(client, "alice")
    assert client.post("/ai/send", data={"text": "   "}).status_code == 400


def test_button_click_only_works_once_and_only_for_offered_data(client):
    _register(client, "alice")
    session, account = _db(client), _account_id(client)
    asked = post_agent_message(session, account_id=account, room_id=None, text="确认？",
                               buttons=[[("确认", "ok:k1")]])
    session.commit()
    bad = client.post("/ai/button", data={"data": "ok:伪造", "message_id": asked.id})
    assert bad.status_code == 409
    good = client.post("/ai/button", data={"data": "ok:k1", "message_id": asked.id})
    assert good.status_code == 200
    again = client.post("/ai/button", data={"data": "ok:k1", "message_id": asked.id})
    assert again.status_code == 409
    assert client.get("/ai/poll").json()["messages"][0]["buttons_used"] is True


def test_closed_room_refuses_new_messages_but_still_shows_history(client):
    _register(client, "alice")
    session, account = _db(client), _account_id(client)
    room = open_room(session, account_id=account, title="💬 某篇")
    post_agent_message(session, account_id=account, room_id=room.id, text="历史")
    from domain.ai_control import close_room
    close_room(session, account_id=account, room_id=room.id)
    session.commit()
    assert client.post("/ai/send", data={"text": "还想问", "room": room.id}).status_code == 409
    shown = client.get(f"/ai/poll?room={room.id}").json()
    assert [m["body"] for m in shown["messages"]] == ["历史"]
    assert shown["rooms"] == [{"id": room.id, "title": "💬 某篇", "status": "closed", "telegram": False,
                               "paper": False}]


def test_delete_room_removes_it_and_its_messages(client):
    _register(client, "alice")
    session, account = _db(client), _account_id(client)
    room = open_room(session, account_id=account, title="聊")
    post_agent_message(session, account_id=account, room_id=room.id, text="hi")
    session.commit()
    assert client.post(f"/ai/rooms/{room.id}/delete").status_code == 200
    assert client.get("/ai/poll").json()["rooms"] == []
    assert client.get(f"/ai/poll?room={room.id}").status_code == 404


def test_one_account_cannot_read_or_use_another_accounts_room(client):
    _register(client, "alice")
    session, account = _db(client), _account_id(client)
    room = open_room(session, account_id=account, title="alice 的")
    post_agent_message(session, account_id=account, room_id=room.id, text="秘密")
    session.commit()
    _register(client, "bob")
    assert client.get(f"/ai/poll?room={room.id}").status_code == 404
    assert client.post("/ai/send", data={"text": "x", "room": room.id}).status_code == 404
    assert client.post(f"/ai/rooms/{room.id}/delete").status_code == 404
    assert client.get(f"/ai?room={room.id}", follow_redirects=False).headers["location"] == "/ai"
    assert client.get("/ai/poll").json()["rooms"] == []


def test_opening_loads_only_the_latest_page_and_history_loads_older(client, monkeypatch):
    from app.pages.ai_control import page
    monkeypatch.setattr(page, "PAGE_SIZE", 3)
    _register(client, "pager")
    session = _db(client)
    account = _account_id(client, "pager")
    for n in range(8):
        post_agent_message(session, account_id=account, room_id=None, text=f"m{n}")
    session.commit()
    first = client.get("/ai/poll").json()
    assert [m["body"] for m in first["messages"]] == ["m5", "m6", "m7"] and first["has_more"]
    older = client.get(f"/ai/history?before={first['messages'][0]['id']}").json()
    assert [m["body"] for m in older["messages"]] == ["m2", "m3", "m4"] and older["has_more"]
    last = client.get(f"/ai/history?before={older['messages'][0]['id']}").json()
    assert [m["body"] for m in last["messages"]] == ["m0", "m1"] and not last["has_more"]
    newer = client.get(f"/ai/poll?after={first['messages'][-1]['id']}").json()
    assert newer["messages"] == [] and not newer["has_more"]
    assert client.get("/ai/history?before=1&room=999").status_code == 404


def test_page_ships_the_latest_messages_in_the_first_response(client):
    _register(client, "firstpaint")
    session = _db(client)
    account = _account_id(client, "firstpaint")
    post_agent_message(session, account_id=account, room_id=None, text="visible-on-first-paint")
    session.commit()
    assert "visible-on-first-paint" in client.get("/ai").text


def test_page_script_never_hands_draw_straight_to_foreach(client):
    """forEach 会把下标当第二个参数传给回调：下标 ≥1 的消息被当成「更早的」而没画出来，
    表现成命令栏空白/消息一条条蹦（beta5 的 bug）。脚本里必须包一层函数。"""
    _register(client, "foreach")
    assert "forEach(draw)" not in client.get("/ai").text


def _two_segments(client, name):
    """造两段已收口的命令对话（用「换个话题」切开，不用改消息时间）。"""
    _register(client, name)
    session, account = _db(client), _account_id(client, name)
    for topic, reply in (("找认知韧性的文献", "APOE4 风险升高"), ("看看今天的任务", "<b>没有任务</b>")):
        post_user_text(session, account_id=account, room_id=None, text=topic)
        post_agent_message(session, account_id=account, room_id=None, text=reply)
        post_topic_break(session, account_id=account)
    session.commit()
    return session, account


def test_directory_syncs_lists_searches_and_opens_a_segment(client):
    session, account = _two_segments(client, "alice")
    listed = client.get("/ai/segments").json()
    assert [s["title"] for s in listed["segments"]] == ["看看今天的任务", "找认知韧性的文献"]
    assert not listed["has_more"] and listed["segments"][0]["date"]
    # 接口里切的段已经提交：另开的 Session 能读到
    assert list_segments(_db(client), account_id=account)[1] == 2
    first = listed["segments"][1]
    set_segment_card(session, account_id=account, segment_id=first["id"], title="认知韧性",
                     summary="查了风险基因", tags=["基因"])
    session.commit()
    [found] = client.get("/ai/segments", params={"q": " APOE4 "}).json()["segments"]
    assert (found["title"], found["summary"], found["tags"]) == ("认知韧性", "查了风险基因", ["基因"])
    assert client.get("/ai/segments", params={"q": "查无此词"}).json() == {"segments": [], "has_more": False}
    opened = client.get(f"/ai/segments/{first['id']}").json()
    assert [(m["direction"], m["body"]) for m in opened["messages"]] == [
        ("in", "找认知韧性的文献"), ("out", "APOE4 风险升高")]


def test_directory_pages_with_offset(client, monkeypatch):
    from app.pages.ai_control import page
    monkeypatch.setattr(page, "SEGMENT_PAGE_SIZE", 1)
    _two_segments(client, "alice")
    first = client.get("/ai/segments").json()
    assert [s["title"] for s in first["segments"]] == ["看看今天的任务"] and first["has_more"]
    second = client.get("/ai/segments?offset=1").json()
    assert [s["title"] for s in second["segments"]] == ["找认知韧性的文献"] and not second["has_more"]
    assert client.get("/ai/segments?offset=-1").status_code == 422


def test_directory_is_private_to_the_account(client):
    _two_segments(client, "alice")
    segment_id = client.get("/ai/segments").json()["segments"][0]["id"]
    _register(client, "bob")
    assert client.get("/ai/segments").json()["segments"] == []
    assert client.get("/ai/segments", params={"q": "APOE4"}).json()["segments"] == []
    assert client.get(f"/ai/segments/{segment_id}").status_code == 404


def test_directory_button_is_only_on_the_command_tab(client):
    _register(client, "alice")
    session, account = _db(client), _account_id(client)
    room = open_room(session, account_id=account, title="聊")
    session.commit()
    # 切标签在页面内完成，目录总是渲染好的；在别的会话里整块藏起来
    assert '<div id="aic-dir-wrap">' in client.get("/ai").text
    assert '<div id="aic-dir-wrap" hidden>' in client.get(f"/ai?room={room.id}").text


def test_poll_reports_the_latest_message_of_every_room(client):
    """页面靠它发现看不见的会话里来了回复（未读点）、哪些在等回复（思考中）。"""
    _register(client, "alice")
    session, account = _db(client), _account_id(client)
    answered = open_room(session, account_id=account, title="答过了")
    asking = open_room(session, account_id=account, title="在等")
    open_room(session, account_id=account, title="空的")
    post_user_text(session, account_id=account, room_id=answered.id, text="问")
    reply = post_agent_message(session, account_id=account, room_id=answered.id, text="答")
    question = post_user_text(session, account_id=account, room_id=asking.id, text="还没回")
    command = post_user_text(session, account_id=account, room_id=None, text="命令")
    # 记忆条目、压缩摘要、换话题标记不算「回复」
    note = post_memory_turn(session, account_id=account, user_text="命令", note="n")
    post_memory_summary(session, account_id=account, summary="摘要", covers_through=note)
    post_topic_break(session, account_id=account)
    session.commit()
    expected = {"0": {"id": command.id, "direction": "in"},
                str(answered.id): {"id": reply.id, "direction": "out"},
                str(asking.id): {"id": question.id, "direction": "in"}}
    assert client.get("/ai/poll").json()["latest"] == expected
    assert client.get(f"/ai/poll?room={asking.id}&after={question.id}").json()["latest"] == expected
    _register(client, "bob")
    assert client.get("/ai/poll").json()["latest"] == {}


def _paper_room(client, name="alice"):
    """一篇文献 + 一个聊天会话 + 绑着它的 AI 控制会话。"""
    _register(client, name)
    session, account = _db(client), _account_id(client, name)
    library = default_library_for_account(session, account)
    work = create_work(session, library_id=library.id, title="认知韧性综述")
    thread = create_thread(session, work_id=work.id, account_id=account)
    room = open_room(session, account_id=account, title="💬 认知韧性综述")
    bind_chat_thread(session, account_id=account, room_id=room.id, chat_thread_id=thread.id)
    session.commit()
    return session, account, work, room


def test_paper_room_embeds_the_library_chat_of_that_thread(client):
    _session, _account, work, room = _paper_room(client)
    [listed] = client.get("/ai/poll").json()["rooms"]
    assert listed["paper"] is True
    url = client.get(f"/ai/rooms/{room.id}/paper").json()["embed_url"]
    assert url.startswith("/l/") and f"/works/{work.id}/chat?thread_id=" in url and url.endswith("&embed=1")
    assert client.get(url).status_code == 200


def test_rooms_without_a_paper_use_the_normal_view(client):
    session, account, work, room = _paper_room(client)
    plain = open_room(session, account_id=account, title="没绑论文")
    session.commit()
    assert client.get(f"/ai/rooms/{plain.id}/paper").json() == {"embed_url": None}
    soft_delete_work(session, work.id)
    session.commit()
    assert client.get(f"/ai/rooms/{room.id}/paper").json() == {"embed_url": None}


def test_embed_url_is_private_to_the_account(client):
    _session, _account, _work, room = _paper_room(client)
    _register(client, "bob")
    assert client.get(f"/ai/rooms/{room.id}/paper").status_code == 404
    # 就算 bob 自己的会话绑上了别人的聊天会话 id，也什么都看不到
    session, bob = _db(client), _account_id(client, "bob")
    bind_test_tenant(session, bob, 2)
    mine = open_room(session, account_id=bob, title="bob 的")
    bind_chat_thread(session, account_id=bob, room_id=mine.id, chat_thread_id=1)
    session.commit()
    assert client.get(f"/ai/rooms/{mine.id}/paper").json() == {"embed_url": None}
