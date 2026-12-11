"""设置页的「Telegram 命令机器人」卡片：开关、命令频道、复用已有 bot 加新频道。"""

import json

import httpx
import pytest

from infra.db import bind_test_tenant

#: 要借 REST 的测试辅助；规则 7 挪走 app/api/v1 时跳过，不当成收集错误
_helpers = pytest.importorskip("app.api.v1.tests.helpers")
api_token, register = _helpers.api_token, _helpers.register

from app.bot.config import get_bot_settings, load_active_configs  # noqa: E402
from app.shell.deps import db as db_dependency  # noqa: E402
from app.shell.deps import telegram_transport as telegram_transport_dependency  # noqa: E402


def _login(client, username):
    register(client, username=username, email=f"{username}@example.org")


def _session(client):
    gen = client.app.dependency_overrides[db_dependency]()
    return bind_test_tenant(next(gen))


def _add_destination(client, token, *, chat_id="-100111", bot_token="111:AAA", name="推送"):
    response = client.post("/api/extension/telegram/destinations", headers={"X-Api-Key": token},
                           json={"name": name, "chat_id": chat_id, "bot_token": bot_token})
    assert response.status_code == 200, response.text
    return response.json()["id"]


def test_cannot_turn_on_without_a_channel(client):
    _login(client, "tb2")
    response = client.post("/settings/telegram-bot", data={"enabled": "on", "idle_minutes": "30"})
    assert response.status_code in (200, 303)
    assert "要先选一个命令频道" in unquote_location(response) + response.text
    session = _session(client)
    assert get_bot_settings(session, 1).enabled is False
    assert load_active_configs(session) == []


def unquote_location(response):
    from urllib.parse import unquote
    return unquote(str(response.url))


def test_pick_existing_destination_and_enable(client):
    _login(client, "tb3")
    token = api_token(client)
    dest = _add_destination(client, token)
    client.post("/settings/telegram-bot", data={"enabled": "on", "destination_id": str(dest),
                                                "idle_minutes": "45"})
    session = _session(client)
    settings = get_bot_settings(session, 1)
    assert (settings.enabled, settings.destination_id, settings.idle_minutes) == (True, dest, 45)
    [config] = load_active_configs(session)
    assert (config.account_id, config.destination_id, config.idle_minutes) == (1, dest, 45)
    assert "已开启" in client.get("/settings?tab=telegram").text


def test_add_destination_reusing_an_existing_bots_token(client):
    _login(client, "tb5")
    token = api_token(client)
    dest = _add_destination(client, token, bot_token="222:BBB")
    client.post("/settings/telegram/destinations", data={
        "chat_id": "-100999", "thread_id": "9", "name": "命令话题", "reuse_destination_id": str(dest)})
    session = _session(client)
    from features.chat_delivery import destination_credentials, list_telegram_destinations
    rows = list_telegram_destinations(session, 1)
    assert len(rows) == 2
    new = next(r for r in rows if r.id != dest)
    assert new.is_default is False and next(r for r in rows if r.id == dest).is_default is True   # 不抢默认
    row, bot_token = destination_credentials(session, account_id=1, destination_id=new.id)
    assert (row.config["chat_id"], row.config["thread_id"], bot_token) == ("-100999", 9, "222:BBB")
    assert get_bot_settings(session, 1).destination_id is None      # 加目的地不替用户选命令频道


def test_destination_row_actions_enable_default_check_delete(client):
    _login(client, "tb11")
    token = api_token(client)
    a = _add_destination(client, token, chat_id="-100a", name="甲")
    b = _add_destination(client, token, chat_id="-100b", name="乙")
    from features.chat_delivery import list_telegram_destinations

    def rows():
        return {r.id: r for r in list_telegram_destinations(_session(client), 1)}

    client.post(f"/settings/telegram/destinations/{b}/default")
    assert rows()[b].is_default and not rows()[a].is_default
    client.post(f"/settings/telegram/destinations/{b}/enabled", data={"enabled": "0"})
    assert rows()[b].enabled is False
    client.post(f"/settings/telegram/destinations/{b}/enabled", data={"enabled": "1"})
    assert rows()[b].enabled is True

    ok = {"ok": True, "result": {"username": "mybot"}}
    _tg(client, lambda r: httpx.Response(200, json=ok))
    try:
        client.post(f"/settings/telegram/destinations/{a}/check")
    finally:
        client.app.dependency_overrides.pop(telegram_transport_dependency, None)
    assert rows()[a].last_check_ok is True and "mybot" in rows()[a].last_check_message
    page = client.get("/settings?tab=telegram").text
    assert "★ 默认推送" in page and "上次测试" in page and "mybot" in page

    client.post(f"/settings/telegram/destinations/{a}/delete")
    assert set(rows()) == {b}


def test_deleting_the_command_destination_switches_the_bot_off(client):
    _login(client, "tb13")
    token = api_token(client)
    dest = _add_destination(client, token)
    client.post("/settings/telegram-bot", data={"enabled": "on", "destination_id": str(dest)})
    assert get_bot_settings(_session(client), 1).enabled is True
    r = client.post(f"/settings/telegram/destinations/{dest}/delete")
    assert "命令机器人已关闭" in unquote_location(r) + r.text
    after = get_bot_settings(_session(client), 1)
    assert after.enabled is False and after.destination_id is None
    assert load_active_configs(_session(client)) == []


def _tg(client, handler):
    client.app.dependency_overrides[telegram_transport_dependency] = lambda: httpx.MockTransport(handler)


def test_auto_topic_is_created_in_the_push_group_and_selected(client):
    _login(client, "tb9")
    token = api_token(client)
    push = _add_destination(client, token, chat_id="-100888", bot_token="555:EEE")
    seen = []

    def handler(request):
        seen.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
        return httpx.Response(200, json={"ok": True, "result": {"message_thread_id": 42}})

    _tg(client, handler)
    try:
        client.post("/settings/telegram-bot/auto-topic", data={"reuse_destination_id": str(push)})
    finally:
        client.app.dependency_overrides.pop(telegram_transport_dependency, None)
    assert seen == [("createForumTopic", {"chat_id": "-100888", "name": "📚 文献命令"})]
    session = _session(client)
    settings = get_bot_settings(session, 1)
    from features.chat_delivery import destination_credentials
    row, bot_token = destination_credentials(session, account_id=1, destination_id=settings.destination_id)
    assert (row.config["chat_id"], row.config["thread_id"], bot_token) == ("-100888", 42, "555:EEE")
    assert settings.destination_id != push and settings.enabled is False


# ── 通用（Apprise）目的地 + 意图推送去向 ─────────────────────────────────────

_DISCORD = "discord://123456789012345678/abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab"


def _destinations(client):
    from features.chat_delivery import list_destinations
    return list_destinations(_session(client), 1)


def test_add_apprise_destination_hides_the_url_and_the_first_becomes_default(client):
    _login(client, "tb20")
    response = client.post("/settings/telegram/apprise", data={"name": "我的 Discord", "url": _DISCORD})
    assert response.status_code == 200
    row = _destinations(client)[0]
    assert (row.kind, row.name, row.is_default, row.has_secret) == (
        "apprise_destination", "我的 Discord", True, True)
    assert _DISCORD not in client.get("/settings?tab=telegram").text      # URL 是密文，页面上看不到
    assert "通用 · discord" in client.get("/settings?tab=telegram").text


def test_apprise_refuses_bad_and_generic_webhook_urls(client):
    _login(client, "tb21")
    for bad in ("json://10.0.0.1/x", "http://169.254.169.254/", "bogus://x"):
        client.post("/settings/telegram/apprise", data={"name": "x", "url": bad})
    assert _destinations(client) == []


def test_intent_edit_form_saves_the_chosen_destinations_and_empty_means_default(client):
    from domain.intents import list_intent_destination_ids
    _login(client, "tb23")
    client.post("/settings/telegram/apprise", data={"name": "D", "url": _DISCORD})
    client.post("/settings/intents/create", data={"name": "意图", "question_text": "问题"})
    session = _session(client)
    from domain.intents import list_intents
    intent = list_intents(session, account_id=1)[0]
    dest = _destinations(client)[0]
    form = {"name": "意图", "question_text": "问题", "candidate_limit": "40", "lookback_days": "7",
            "search_kinds": "literature", "route_form": "1"}
    client.post(f"/settings/intents/{intent.id}/update", data={**form, "destination_ids": str(dest.id)})
    assert list_intent_destination_ids(_session(client), intent.id) == [dest.id]
    # 没带 route_form（别的入口/旧表单）不碰路由
    client.post(f"/settings/intents/{intent.id}/update", data=form | {"route_form": ""})
    assert list_intent_destination_ids(_session(client), intent.id) == [dest.id]
    client.post(f"/settings/intents/{intent.id}/update", data=form)       # 带标记但都没勾 = 回到跟随默认
    assert list_intent_destination_ids(_session(client), intent.id) == []


def test_auto_created_command_topic_is_command_only_and_never_a_push_target(client):
    from features.chat_delivery import list_push_targets
    _login(client, "tb26")
    token = api_token(client)
    source = _add_destination(client, token)
    sent = []

    def handler(request):
        sent.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, json={"ok": True, "result": {"message_thread_id": 42}})

    client.app.dependency_overrides[telegram_transport_dependency] = lambda: httpx.MockTransport(handler)
    try:
        client.post("/settings/telegram-bot/auto-topic", data={"reuse_destination_id": str(source)})
    finally:
        client.app.dependency_overrides.pop(telegram_transport_dependency, None)
    rows = _destinations(client)
    assert [r.config.get("purposes") for r in rows if r.config.get("thread_id")] == [["command"]]
    assert [r.id for r in list_push_targets(_session(client), 1)] == [source]


def test_destination_routes_refuse_someone_elses_destination(client):
    _login(client, "tb12")
    for path in ("default", "enabled", "check", "delete"):
        r = client.post(f"/settings/telegram/destinations/99999/{path}", data={"enabled": "0"})
        assert "没有这条 Telegram 目的地" in unquote_location(r) + r.text


# ── ⑦：显示机器人编号、一起换令牌、命令频道的提醒 ────────────────────────────

def test_page_shows_which_bot_each_destination_uses_and_the_one_per_instance_warning(client, monkeypatch):
    from infra.config import settings
    monkeypatch.setattr(settings(), "instance_name", "开发")
    _login(client, "tb21")
    token = api_token(client)
    a = _add_destination(client, token, chat_id="-100a", bot_token="111:AAA", name="甲")
    _add_destination(client, token, chat_id="-100b", bot_token="111:AAA", name="乙")
    _add_destination(client, token, chat_id="-100c", bot_token="222:BBB", name="丙")
    client.post("/settings/telegram-bot", data={"enabled": "on", "destination_id": str(a)})
    page = client.get("/settings?tab=telegram").text
    assert "机器人 <code>111</code>（2 条共用）" in page and "机器人 <code>222</code>" in page
    assert "现在用的机器人：<code>111</code>" in page and "「<strong>开发</strong>」实例" in page
    assert "同一个机器人同一时刻只能在一个实例里收命令" in page
    assert "111:AAA" not in page and "222:BBB" not in page                    # 令牌本身不出现在页面上


def test_replace_token_route_updates_the_shared_bot_and_reports_how_many(client):
    from features.chat_delivery import destination_credentials
    _login(client, "tb22")
    token = api_token(client)
    a = _add_destination(client, token, chat_id="-100a", bot_token="111:AAA", name="甲")
    b = _add_destination(client, token, chat_id="-100b", bot_token="111:AAA", name="乙")
    _tg(client, lambda r: httpx.Response(200, json={"ok": True, "result": {"username": "newbot"}}))
    try:
        r = client.post(f"/settings/telegram/destinations/{a}/token", data={"new_token": "111:NEW"})
    finally:
        client.app.dependency_overrides.pop(telegram_transport_dependency, None)
    assert "共 2 条目的地一起更新" in unquote_location(r) + r.text
    session = _session(client)
    assert [destination_credentials(session, account_id=1, destination_id=x)[1] for x in (a, b)] == ["111:NEW"] * 2


def test_replace_token_with_a_bad_token_changes_nothing_and_says_so(client):
    from features.chat_delivery import destination_credentials
    _login(client, "tb23")
    token = api_token(client)
    a = _add_destination(client, token, bot_token="111:AAA")
    _tg(client, lambda r: httpx.Response(401, json={"ok": False, "description": "Unauthorized"}))
    try:
        r = client.post(f"/settings/telegram/destinations/{a}/token", data={"new_token": "111:BAD"})
    finally:
        client.app.dependency_overrides.pop(telegram_transport_dependency, None)
    assert "一条都没改" in unquote_location(r) + r.text
    assert destination_credentials(_session(client), account_id=1, destination_id=a)[1] == "111:AAA"


# ── ⑦ e：在另一个群里重建这套话题（页面） ───────────────────────────────────

def _mirror_setup(client):
    _login(client, "tb31")
    token = api_token(client)
    push = _add_destination(client, token, chat_id="-100old", bot_token="111:AAA", name="文献推送-Topic 2（从 v1 迁移）")
    session = _session(client)
    from domain.connections import update_connection
    update_connection(session, push, config={**_cfg(session, push), "thread_id": 2})
    session.commit()
    target = _add_destination(client, token, chat_id="-100new", bot_token="222:BBB", name="新群 General")
    return push, target


def _cfg(session, destination_id):
    from domain.connections import get_connection
    return dict(get_connection(session, destination_id).config)


def test_telegram_tab_offers_the_rebuild_card_only_when_there_is_something_to_copy(client):
    _login(client, "tb30")
    assert "在另一个群里重建这套话题" not in client.get("/settings?tab=telegram").text


def test_mirror_preview_lists_sources_with_editable_titles_and_changes_nothing(client):
    push, target = _mirror_setup(client)
    page = client.get("/settings/telegram/mirror", params={"source": "-100old", "target_id": str(target)})
    assert page.status_code == 200
    assert 'name="titles" value="文献推送-Topic 2"' in page.text and "不会改你现在选中的" in page.text
    assert "在另一个群里重建这套话题" in client.get("/settings?tab=telegram").text


def test_mirror_run_builds_in_the_new_group_and_reports(client):
    push, target = _mirror_setup(client)
    counter = iter(range(500, 600))
    _tg(client, lambda r: httpx.Response(200, json={"ok": True, "result": {"message_thread_id": next(counter)}}))
    try:
        r = client.post("/settings/telegram/mirror", data={
            "source": "-100old", "target_id": str(target), "source_ids": [str(push)], "titles": ["文献推送"]})
    finally:
        client.app.dependency_overrides.pop(telegram_transport_dependency, None)
    assert "新建 1 个话题和目的地" in unquote_location(r) + r.text
    from features.chat_delivery import list_telegram_destinations
    copies = [row for row in list_telegram_destinations(_session(client), 1) if row.config.get("mirrored_from")]
    assert [(c.name, c.config["chat_id"], c.config["thread_id"]) for c in copies] == [("文献推送（新群 General）", "-100new", 500)]


def test_mirror_needs_both_groups_and_login(client):
    assert client.get("/settings/telegram/mirror", follow_redirects=False).status_code in (303, 401)
    _login(client, "tb32")
    r = client.get("/settings/telegram/mirror")
    assert "先选旧群和新群那条目的地" in unquote_location(r) + r.text


# ── ⑧：设置页的提示放进对应卡片 ──────────────────────────────────────────────

def test_redirect_after_an_action_names_the_card_the_message_belongs_to(client):
    _login(client, "tb40")
    r = client.post("/settings/telegram-bot", data={"enabled": "on", "idle_minutes": "30"}, follow_redirects=False)
    location = unquote_location(r) if r.status_code == 200 else r.headers["location"]
    assert "at=telegram" in location and location.endswith("#telegram")


def test_the_banner_carries_the_card_id_so_the_page_script_can_move_it_into_that_card(client):
    _login(client, "tb41")
    page = client.get("/settings", params={"tab": "telegram", "error": "出错了", "at": "telegram"}).text
    assert 'data-ld-slot="telegram"' in page and "出错了" in page and 'id="telegram"' in page


def test_an_unknown_card_name_is_ignored_and_the_message_stays_at_the_top(client):
    _login(client, "tb42")
    page = client.get("/settings", params={"tab": "telegram", "error": "出错了", "at": "no-such-card"}).text
    assert "出错了" in page and "data-ld-slot" not in page.split("<script>")[0]
