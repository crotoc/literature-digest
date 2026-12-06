import pytest

from domain.ai_control import (
    RoomNotFound,
    accounts_with_pending,
    claim_pending,
    close_room,
    delete_room,
    list_messages,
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
