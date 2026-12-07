"""命令对话的分段与目录。"""

from datetime import timedelta

import pytest

from domain.ai_control import (
    SegmentNotFound,
    list_messages,
    list_segments,
    open_room,
    post_agent_message,
    post_topic_break,
    post_user_text,
    segment_messages,
    segments_to_describe,
    set_segment_card,
    sync_segments,
)
from domain.ai_control.models import AiControlMessage

A, B = 1, 2


def _say(db, text, *, minutes_ago=0, direction="in", account=A):
    from domain.ai_control.segments import _now
    if direction == "in":
        message = post_user_text(db, account_id=account, room_id=None, text=text)
    else:
        message = post_agent_message(db, account_id=account, room_id=None, text=text)
    db.get(AiControlMessage, message.id).created_at = _now() - timedelta(minutes=minutes_ago)
    db.flush()
    return message


def test_a_long_pause_cuts_a_segment_and_the_ongoing_one_is_not_stored(db):
    _say(db, "帮我找认知韧性的文献", minutes_ago=300)
    _say(db, "找到 id=1640 这篇", direction="out", minutes_ago=299)
    _say(db, "看看今天的任务", minutes_ago=100)
    _say(db, "刚刚说的这句", minutes_ago=1)                       # 还在进行中
    assert sync_segments(db, account_id=A) == 2
    segments, total = list_segments(db, account_id=A)
    assert total == 2 and [s.title for s in segments] == ["看看今天的任务", "帮我找认知韧性的文献"]
    assert segments[1].work_ids == [1640]
    assert sync_segments(db, account_id=A) == 0                   # 幂等


def test_changing_topic_cuts_without_a_pause_and_the_marker_is_invisible(db):
    _say(db, "话题一", minutes_ago=100)
    post_topic_break(db, account_id=A)
    _say(db, "话题二", minutes_ago=99)
    assert sync_segments(db, account_id=A) == 2
    assert [m.body for m in list_messages(db, account_id=A, room_id=None)] == ["话题一", "话题二"]


def test_very_long_stretches_are_cut_by_size(db):
    for i in range(10):
        _say(db, "长" * 2000, minutes_ago=200 - i)
    sync_segments(db, account_id=A)
    segments, total = list_segments(db, account_id=A)
    assert total >= 3 and all(len(segment_messages(db, account_id=A, segment_id=s.id)) <= 4 for s in segments)


def test_the_index_searches_titles_cards_and_the_raw_text(db):
    _say(db, "聊聊那个基因", minutes_ago=300)
    _say(db, "APOE4 的结论是风险升高", direction="out", minutes_ago=299)
    _say(db, "另一件事", minutes_ago=100)
    sync_segments(db, account_id=A)
    by_text, total = list_segments(db, account_id=A, query="APOE4")
    assert total == 1 and by_text[0].title == "聊聊那个基因"
    other = list_segments(db, account_id=A, query="另一件")[0][0]
    set_segment_card(db, account_id=A, segment_id=other.id, title="导出备份", summary="讨论了迁移", tags=["迁移", "备 份"])
    assert [s.id for s in list_segments(db, account_id=A, query="迁移")[0]] == [other.id]
    card = list_segments(db, account_id=A, query="备-份")[0][0]
    assert card.title == "导出备份" and card.described and card.tags == ["迁移", "备-份"]
    assert list_segments(db, account_id=A, query="100%")[1] == 0


def test_reading_a_segment_and_privacy_and_chat_rooms_are_left_out(db):
    _say(db, "我的话", minutes_ago=300)
    room = open_room(db, account_id=A, title="聊文献")
    post_agent_message(db, account_id=A, room_id=room.id, text="论文聊天不进目录")
    sync_segments(db, account_id=A)
    [segment] = list_segments(db, account_id=A)[0]
    assert [m.body for m in segment_messages(db, account_id=A, segment_id=segment.id)] == ["我的话"]
    assert list_segments(db, account_id=B)[1] == 0
    with pytest.raises(SegmentNotFound):
        segment_messages(db, account_id=B, segment_id=segment.id)
    assert [s.id for s in segments_to_describe(db, account_id=A)] == [segment.id]
