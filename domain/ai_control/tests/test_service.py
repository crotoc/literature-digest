import pytest

from domain.ai_control import (
    RoomNotFound,
    accounts_with_pending,
    claim_pending,
    close_room,
    delete_room,
    list_messages,
    list_recent,
    list_rooms,
    open_room,
    post_agent_message,
    post_user_button,
    post_user_text,
)

A, B = 1, 2


def test_user_text_waits_until_the_bot_claims_it(db):
    post_user_text(db, account_id=A, room_id=None, text="  你好  ")
    assert accounts_with_pending(db) == [A]
    claimed = claim_pending(db, account_id=A)
    assert [(m.kind, m.body, m.room_id) for m in claimed] == [("text", "你好", None)]
    assert accounts_with_pending(db) == []
    assert claim_pending(db, account_id=A) == []


def test_empty_message_is_refused(db):
    with pytest.raises(ValueError):
        post_user_text(db, account_id=A, room_id=None, text="   ")


def test_messages_come_back_in_order_and_after_a_cursor(db):
    post_user_text(db, account_id=A, room_id=None, text="一")
    reply = post_agent_message(db, account_id=A, room_id=None, text="二")
    post_user_text(db, account_id=A, room_id=None, text="三")
    allm = list_messages(db, account_id=A, room_id=None)
    assert [m.body for m in allm] == ["一", "二", "三"]
    assert [m.direction for m in allm] == ["in", "out", "in"]
    assert [m.body for m in list_messages(db, account_id=A, room_id=None, after_id=reply.id)] == ["三"]


def test_rooms_keep_their_messages_apart(db):
    room = open_room(db, account_id=A, title="💬 某篇文献")
    post_agent_message(db, account_id=A, room_id=room.id, text="房间里")
    post_agent_message(db, account_id=A, room_id=None, text="命令栏")
    assert [m.body for m in list_messages(db, account_id=A, room_id=room.id)] == ["房间里"]
    assert [m.body for m in list_messages(db, account_id=A, room_id=None)] == ["命令栏"]


def test_button_click_is_an_event_and_hides_the_buttons(db):
    asked = post_agent_message(db, account_id=A, room_id=None, text="确认吗？",
                               buttons=[[("✅ 确认", "ok:k1"), ("❌ 取消", "no:k1")]])
    assert asked.buttons == [[("✅ 确认", "ok:k1"), ("❌ 取消", "no:k1")]]
    post_user_button(db, account_id=A, room_id=None, data="ok:k1", message_id=asked.id)
    event = claim_pending(db, account_id=A)[0]
    assert (event.kind, event.body) == ("button", "ok:k1")
    shown = list_messages(db, account_id=A, room_id=None)[0]
    assert shown.buttons_used is True
    # 同一个按钮不能点第二次
    with pytest.raises(RoomNotFound):
        post_user_button(db, account_id=A, room_id=None, data="ok:k1", message_id=asked.id)


def test_button_data_must_be_one_the_bot_offered(db):
    asked = post_agent_message(db, account_id=A, room_id=None, text="?", buttons=[[("好", "ok:k1")]])
    with pytest.raises(RoomNotFound):
        post_user_button(db, account_id=A, room_id=None, data="ok:伪造", message_id=asked.id)
    assert claim_pending(db, account_id=A) == []


def test_accounts_cannot_touch_each_others_rooms_or_buttons(db):
    room = open_room(db, account_id=A, title="我的")
    with pytest.raises(RoomNotFound):
        post_user_text(db, account_id=B, room_id=room.id, text="偷发")
    with pytest.raises(RoomNotFound):
        list_messages(db, account_id=B, room_id=room.id)
    with pytest.raises(RoomNotFound):
        delete_room(db, account_id=B, room_id=room.id)
    asked = post_agent_message(db, account_id=A, room_id=None, text="?", buttons=[[("好", "ok:k")]])
    with pytest.raises(RoomNotFound):
        post_user_button(db, account_id=B, room_id=None, data="ok:k", message_id=asked.id)
    assert list_rooms(db, account_id=B) == []


def test_close_keeps_history_delete_removes_it(db):
    room = open_room(db, account_id=A, title="聊")
    post_agent_message(db, account_id=A, room_id=room.id, text="hi")
    close_room(db, account_id=A, room_id=room.id)
    assert [(r.title, r.status) for r in list_rooms(db, account_id=A)] == [("聊", "closed")]
    assert len(list_messages(db, account_id=A, room_id=room.id)) == 1
    delete_room(db, account_id=A, room_id=room.id)
    assert list_rooms(db, account_id=A) == []


# ── Telegram 镜像 ────────────────────────────────────────────────────────

from domain.ai_control import (  # noqa: E402
    bind_chat_thread,
    get_room,
    get_room_by_topic,
    link_room,
    list_buttons_to_clear,
    list_unmirrored,
    mark_buttons_cleared,
    mark_mirrored,
    note_mirror_failure,
    post_telegram_button,
    rooms_pending_topic,
    unlink_telegram,
)


def test_nothing_is_queued_for_telegram_when_the_account_has_no_telegram(db):
    post_user_text(db, account_id=A, room_id=None, text="桌面说")
    post_agent_message(db, account_id=A, room_id=None, text="回复")
    assert list_unmirrored(db, account_id=A) == []


def test_web_and_agent_messages_queue_for_telegram_but_telegram_origin_does_not(db):
    post_user_text(db, account_id=A, room_id=None, text="桌面说", mirror=True)
    post_agent_message(db, account_id=A, room_id=None, text="回复", mirror=True)
    post_user_text(db, account_id=A, room_id=None, text="电报说", origin="telegram", mirror=True)
    queued = list_unmirrored(db, account_id=A)
    assert [(q.message.origin, q.message.body) for q in queued] == [("web", "桌面说"), ("agent", "回复")]
    assert all(q.room_state == "linked" for q in queued)       # 命令栏随时可发
    mark_mirrored(db, message_id=queued[0].message.id)
    assert [q.message.body for q in list_unmirrored(db, account_id=A)] == ["回复"]


def test_a_room_waits_for_its_topic_and_a_room_taken_off_mirroring_is_not_queued(db):
    room = open_room(db, account_id=A, title="💬 文献", mirror=True)
    assert rooms_pending_topic(db, account_id=A) == []          # 还没绑聊文献会话，先不建话题
    bind_chat_thread(db, account_id=A, room_id=room.id, chat_thread_id=42)
    assert [r.id for r in rooms_pending_topic(db, account_id=A)] == [room.id]
    post_agent_message(db, account_id=A, room_id=room.id, text="房间里", mirror=True)
    waiting = list_unmirrored(db, account_id=A)
    assert [(w.message.body, w.room_state, w.room_thread_id) for w in waiting] == [("房间里", "pending", None)]
    link_room(db, account_id=A, room_id=room.id, thread_id=900, destination_id=3)
    assert list_unmirrored(db, account_id=A)[0].room_thread_id == 900
    assert get_room_by_topic(db, account_id=A, thread_id=900).id == room.id
    # 话题被删：不再镜像，历史保留
    assert unlink_telegram(db, account_id=A, thread_id=900) == 1
    assert get_room(db, account_id=A, room_id=room.id).telegram_state == "off"
    assert get_room_by_topic(db, account_id=A, thread_id=900) is None
    later = post_agent_message(db, account_id=A, room_id=room.id, text="之后", mirror=True)
    assert later.id not in [q.message.id for q in list_unmirrored(db, account_id=A)]


def test_telegram_button_click_marks_it_used_for_the_desktop_too(db):
    asked = post_agent_message(db, account_id=A, room_id=None, text="确认？",
                               buttons=[[("确认", "ok:k1")]], mirror=True)
    mark_mirrored(db, message_id=asked.id, tg_message_id=777)
    event = post_telegram_button(db, account_id=A, tg_message_id=777, data="ok:k1")
    assert (event.kind, event.origin, event.body) == ("button", "telegram", "ok:k1")
    assert claim_pending(db, account_id=A)[0].body == "ok:k1"
    assert list_messages(db, account_id=A, room_id=None)[0].buttons_used is True
    assert list_buttons_to_clear(db, account_id=A) == []          # 点的就是 Telegram 那条，不用再摘
    with pytest.raises(RoomNotFound):                              # 再点一次/点别人的都不行
        post_telegram_button(db, account_id=A, tg_message_id=777, data="ok:k1")
    with pytest.raises(RoomNotFound):
        post_telegram_button(db, account_id=B, tg_message_id=777, data="ok:k1")


def test_desktop_click_leaves_the_telegram_buttons_to_be_cleared(db):
    asked = post_agent_message(db, account_id=A, room_id=None, text="确认？",
                               buttons=[[("确认", "ok:k1")]], mirror=True)
    mark_mirrored(db, message_id=asked.id, tg_message_id=777)
    assert list_buttons_to_clear(db, account_id=A) == []           # 还没人点
    post_user_button(db, account_id=A, room_id=None, data="ok:k1", message_id=asked.id, mirror=True)
    assert list_buttons_to_clear(db, account_id=A) == [(asked.id, 777)]
    mark_buttons_cleared(db, message_id=asked.id)
    assert list_buttons_to_clear(db, account_id=A) == []


def test_a_message_that_keeps_failing_is_given_up_on(db):
    msg = post_agent_message(db, account_id=A, room_id=None, text="x", mirror=True)
    gave_up = [note_mirror_failure(db, message_id=msg.id) for _ in range(5)]
    assert gave_up == [False, False, False, False, True]
    assert list_unmirrored(db, account_id=A) == []


def test_list_recent_gives_the_latest_page_then_older_ones(db):
    for n in range(7):
        post_agent_message(db, account_id=A, room_id=None, text=f"m{n}")
    other = open_room(db, account_id=A, title="别的")
    post_agent_message(db, account_id=A, room_id=other.id, text="别处")
    page, more = list_recent(db, account_id=A, room_id=None, limit=3)
    assert [m.body for m in page] == ["m4", "m5", "m6"] and more
    older, more = list_recent(db, account_id=A, room_id=None, before_id=page[0].id, limit=3)
    assert [m.body for m in older] == ["m1", "m2", "m3"] and more
    oldest, more = list_recent(db, account_id=A, room_id=None, before_id=older[0].id, limit=3)
    assert [m.body for m in oldest] == ["m0"] and not more
    with pytest.raises(RoomNotFound):
        list_recent(db, account_id=B, room_id=other.id)


# ── 机器人记忆、压缩摘要、历史检索 ────────────────────────────────────────────

from domain.ai_control import load_memory, post_memory_summary, post_memory_turn, search_history  # noqa: E402


def test_memory_turns_are_hidden_from_the_page_and_never_mirrored(db):
    post_user_text(db, account_id=A, room_id=None, text="你好")
    post_memory_turn(db, account_id=A, user_text="你好", note="（本轮执行：ls）")
    shown = list_messages(db, account_id=A, room_id=None)
    assert [m.body for m in shown] == ["你好"]
    page, _more = list_recent(db, account_id=A, room_id=None)
    assert [m.body for m in page] == ["你好"]
    from domain.ai_control import list_unmirrored
    assert list_unmirrored(db, account_id=A) == []


def test_load_memory_returns_only_what_the_latest_summary_has_not_covered(db):
    first = post_memory_turn(db, account_id=A, user_text="u1", note="n1")
    second = post_memory_turn(db, account_id=A, user_text="u2", note="n2")
    assert load_memory(db, account_id=A) == ("", [(first, "u1", "n1"), (second, "u2", "n2")])
    post_memory_summary(db, account_id=A, summary="- 早期：u1/n1", covers_through=first)
    third = post_memory_turn(db, account_id=A, user_text="u3", note="n3")
    summary, turns = load_memory(db, account_id=A)
    assert summary == "- 早期：u1/n1" and turns == [(second, "u2", "n2"), (third, "u3", "n3")]
    assert load_memory(db, account_id=B) == ("", [])
    assert "- 早期：u1/n1" in [m.body for m in list_messages(db, account_id=A, room_id=None)]   # 摘要在界面上可见


def test_search_history_finds_by_keyword_pages_and_scopes(db):
    for n in range(5):
        post_user_text(db, account_id=A, room_id=None, text=f"第{n}句 阿尔茨海默")
        post_agent_message(db, account_id=A, room_id=None, text=f"回复{n}")
    other = open_room(db, account_id=A, title="别的")
    post_agent_message(db, account_id=A, room_id=other.id, text="别处也提到阿尔茨海默")
    post_memory_turn(db, account_id=A, user_text="阿尔茨海默", note="记忆条目不该被搜到")
    hits, total = search_history(db, account_id=A, query="阿尔茨海默", limit=3)
    assert total == 5 and [h.body for h in hits] == ["第4句 阿尔茨海默", "第3句 阿尔茨海默", "第2句 阿尔茨海默"]
    older, _ = search_history(db, account_id=A, query="阿尔茨海默", limit=3, before_id=hits[-1].id)
    assert [h.body for h in older] == ["第1句 阿尔茨海默", "第0句 阿尔茨海默"]
    _all, total_all = search_history(db, account_id=A, query="阿尔茨海默", all_rooms=True)
    assert total_all == 6
    assert search_history(db, account_id=B, query="阿尔茨海默")[1] == 0
    assert search_history(db, account_id=A, query="100%_off")[1] == 0                  # 通配符按字面查
