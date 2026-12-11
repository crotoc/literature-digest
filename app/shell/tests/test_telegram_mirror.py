"""在另一个群里重建这套话题：源/目标、命名、意向话题、不改选中项、可重复运行、失败时停下。"""

import itertools
import json

import httpx
import pytest

from app.bot.config import get_bot_settings, save_bot_settings
from app.shell import telegram_mirror as mirror
from domain.connections import models as _connections_models  # noqa: F401
from domain.intents import create_intent
from domain.intents import models as _intents_models  # noqa: F401
from domain.rooms import KIND_INTENT, get_room, list_rooms, set_room
from domain.rooms import models as _rooms_models  # noqa: F401
from features.chat_delivery import (
    PURPOSE_COMMAND,
    PURPOSE_PUSH,
    add_telegram_destination,
    destination_credentials,
    list_telegram_destinations,
    set_default_telegram_destination,
)
from infra.db import new_memory_session

ACCOUNT = 1
OLD, NEW = "-1004313500643", "-1005649850099"


@pytest.fixture()
def db():
    session = new_memory_session()
    try:
        yield session
    finally:
        session.close()


class Telegram:
    def __init__(self, fail_after=None):
        self.calls = []
        self.next_thread = itertools.count(100)
        self.fail_after = fail_after

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content or b"{}")
        self.calls.append((method, request.url.path.split("/")[1], body))
        assert method == "createForumTopic"
        if self.fail_after is not None and len([c for c in self.calls if c[0] == method]) > self.fail_after:
            return httpx.Response(400, json={"ok": False, "description": "Too Many Requests"})
        return httpx.Response(200, json={"ok": True, "result": {"message_thread_id": next(self.next_thread)}})

    def titles(self):
        return [c[2]["name"] for c in self.calls]


@pytest.fixture()
def world(db):
    """旧群里：推送话题（默认）、命令话题（选中）、一个 General（没话题）；推送话题下有两个意向的专属话题。新群里一条 General。"""
    push = add_telegram_destination(db, account_id=ACCOUNT, name="文献推送-Topic 2（从 v1 迁移）", chat_id=OLD,
                                    thread_id=2, bot_token="111:AAA")
    command = add_telegram_destination(db, account_id=ACCOUNT, name="命令话题 文献命令", chat_id=OLD,
                                       thread_id=64, bot_token="111:AAA", purposes=[PURPOSE_COMMAND])
    add_telegram_destination(db, account_id=ACCOUNT, name="旧群 General", chat_id=OLD, bot_token="111:AAA")
    target = add_telegram_destination(db, account_id=ACCOUNT, name="新群 General", chat_id=NEW, bot_token="222:BBB",
                                      purposes=[PURPOSE_COMMAND])
    set_default_telegram_destination(db, account_id=ACCOUNT, destination_id=push.id)
    save_bot_settings(db, ACCOUNT, enabled=True, destination_id=command.id, idle_minutes=30)
    a = create_intent(db, account_id=ACCOUNT, name="阿尔茨海默", question_text="AD")
    b = create_intent(db, account_id=ACCOUNT, name="认知储备", question_text="CR")
    set_room(db, ACCOUNT, KIND_INTENT, a.id, push.id, 31)
    set_room(db, ACCOUNT, KIND_INTENT, b.id, push.id, 32)
    db.commit()
    return {"push": push, "command": command, "target": target, "intents": (a, b)}


def _plan(db, world):
    return mirror.plan_mirror(db, ACCOUNT, source_chat=OLD, target_destination_id=world["target"].id)


def test_titles_are_cleaned_and_only_topic_destinations_are_sources(db, world):
    items = _plan(db, world)
    assert [(i.title, i.is_default, i.is_command, i.intent_topics, i.done) for i in items] == [
        ("文献推送-Topic 2", True, False, 2, False), ("文献命令", False, True, 0, False)]


def test_source_chats_list_groups_with_topic_destinations_except_the_target(db, world):
    assert mirror.source_chats(db, ACCOUNT, NEW) == [(OLD, 2)]
    assert mirror.source_chats(db, ACCOUNT, OLD) == []


def test_run_builds_topics_destinations_and_every_intent_topic_in_the_new_group(db, world):
    tg = Telegram()
    result = mirror.run_mirror(db, ACCOUNT, source_chat=OLD, target_destination_id=world["target"].id,
                               titles={world["push"].id: "文献推送"}, transport=httpx.MockTransport(tg),
                               sleep=lambda s: None)
    assert result.created == ["文献推送", "文献命令"] and result.intent_topics == 2 and not result.failed
    assert tg.titles()[:2] == ["文献推送", "文献命令"] and sorted(tg.titles()[2:]) == ["认知储备", "阿尔茨海默"]
    assert {c[1] for c in tg.calls} == {"bot222:BBB"}                        # 话题建在目标机器人（222）名下
    new = {r.name: r for r in list_telegram_destinations(db, ACCOUNT) if r.config.get("mirrored_from")}
    push_copy = new["文献推送（新群 General）"]
    assert (push_copy.config["chat_id"], push_copy.config["mirrored_from"]) == (NEW, world["push"].id)
    assert destination_credentials(db, account_id=ACCOUNT, destination_id=push_copy.id)[1] == "222:BBB"
    assert PURPOSE_PUSH in (push_copy.config.get("purposes") or [PURPOSE_PUSH])
    assert [get_room(db, ACCOUNT, KIND_INTENT, i.id, push_copy.id) is not None for i in world["intents"]] == [True, True]
    assert new["文献命令（新群 General）"].config["purposes"] == [PURPOSE_COMMAND]


def test_selected_defaults_are_left_alone_unless_asked(db, world):
    mirror.run_mirror(db, ACCOUNT, source_chat=OLD, target_destination_id=world["target"].id,
                      transport=httpx.MockTransport(Telegram()), sleep=lambda s: None)
    assert get_bot_settings(db, ACCOUNT).destination_id == world["command"].id
    rows = {r.id: r for r in list_telegram_destinations(db, ACCOUNT)}
    assert rows[world["push"].id].is_default


def test_switch_moves_default_push_and_command_channel_to_the_copies(db, world):
    result = mirror.run_mirror(db, ACCOUNT, source_chat=OLD, target_destination_id=world["target"].id, switch=True,
                               transport=httpx.MockTransport(Telegram()), sleep=lambda s: None)
    assert sorted(result.switched) == ["命令频道", "默认推送"]
    rows = {r.id: r for r in list_telegram_destinations(db, ACCOUNT)}
    default = next(r for r in rows.values() if r.is_default)
    assert default.config["mirrored_from"] == world["push"].id and default.config["chat_id"] == NEW
    chosen = rows[get_bot_settings(db, ACCOUNT).destination_id]
    assert chosen.config["mirrored_from"] == world["command"].id


def test_running_twice_does_not_create_duplicates(db, world):
    kwargs = dict(source_chat=OLD, target_destination_id=world["target"].id, sleep=lambda s: None)
    first = Telegram()
    mirror.run_mirror(db, ACCOUNT, transport=httpx.MockTransport(first), **kwargs)
    second = Telegram()
    again = mirror.run_mirror(db, ACCOUNT, transport=httpx.MockTransport(second), **kwargs)
    assert again.created == [] and again.skipped == 2 and second.calls == []
    assert len(list_rooms(db, ACCOUNT, owner_kind=KIND_INTENT)) == 4        # 2 个旧的 + 2 个新的，没有重复


def test_failures_are_reported_and_what_was_built_is_kept(db, world):
    tg = Telegram(fail_after=1)                     # 第 1 个成功，之后都被拒
    result = mirror.run_mirror(db, ACCOUNT, source_chat=OLD, target_destination_id=world["target"].id,
                               transport=httpx.MockTransport(tg), sleep=lambda s: None)
    assert result.created == ["文献推送-Topic 2"] and len(result.failed) == 1 and "Too Many Requests" in result.failed[0]
    items = _plan(db, world)
    assert [i.done for i in items] == [True, False]                          # 再点一次只补没做的


def test_same_source_and_target_group_is_refused(db, world):
    with pytest.raises(mirror.MirrorError, match="不能是同一个"):
        mirror.plan_mirror(db, ACCOUNT, source_chat=NEW, target_destination_id=world["target"].id)
