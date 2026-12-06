# ruff: noqa: E501
"""端到端：真 FastAPI 应用（内存库）+ 真 `ExeClient` + 真 `Agent` + `AccountBot._handle`，
只有两样是假的：Telegram（`MockTransport` 记下每条发出的消息）和 LLM（规划器脚本 +
`ai_llm_transport` 打桩）。验证的是「频道里一句话 → 库里真的变了 → 频道里收到回复」。
"""

import json
import threading

import httpx
import pytest

#: 端到端测试要真起 REST 接口；规则 7 挪走 app/api/v1 时跳过，不当成收集错误
_helpers = pytest.importorskip("app.api.v1.tests.helpers")
record, setup = _helpers.record, _helpers.setup

from app.bot.channels import TelegramChannel, chat_matches  # noqa: E402
from app.bot.config import BotConfig  # noqa: E402
from app.bot.exe_client import ExeClient  # noqa: E402
from app.bot.runner import AccountBot  # noqa: E402
from app.shell.deps import ai_llm_transport as ai_llm_transport_dependency  # noqa: E402
from features.command_planner import Plan  # noqa: E402

CHANNEL = "-1001234567890"
BOT_TOKEN = "123:ABC"


class FakeTelegram:
    def __init__(self):
        self.sent = []
        self.answered = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "sendMessage":
            self.sent.append(body)
        elif method == "answerCallbackQuery":
            self.answered.append(body)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    def texts(self):
        return [m["text"] for m in self.sent]


def _bot(client, token, planner, telegram, thread_id=None):
    bot = AccountBot(
        BotConfig(account_id=1, destination_id=1), api_base="http://testserver", stop=threading.Event(),
        telegram_transport=httpx.MockTransport(telegram), planner=planner,
    )
    exe = ExeClient("http://testserver", token, client=client)
    channel = TelegramChannel(bot_token=BOT_TOKEN, chat_id=CHANNEL, command_room=thread_id,
                              transport=httpx.MockTransport(telegram))
    agent = bot._make_agent(exe, channel)
    agent.channel = channel   # 测试用：下面 deliver() 要拿它翻译 Telegram update
    return bot, agent


def deliver(bot, agent, update):
    """把一条 Telegram update 走完整条链：通道翻译（含白名单）→ runner 派发给 Agent。"""
    event = agent.channel.translate(update)
    if event is not None:
        bot._handle(agent, agent.channel, event)


def _post_update(update_id, text, chat_id=CHANNEL, key="channel_post"):
    return {"update_id": update_id, key: {"message_id": update_id, "chat": {"id": int(chat_id), "type": "channel"},
                                          "text": text}}


class Scripted:
    def __init__(self, *plans):
        self.plans = list(plans)

    def __call__(self, messages, commands):
        return self.plans.pop(0)


def run(cmd, **params):
    return Plan(action="run", cmd=cmd, params=params, say=f"做 {cmd}")


def test_chat_matches_id_and_username():
    assert chat_matches("-100123", {"id": -100123})
    assert not chat_matches("-100123", {"id": -100999})
    assert chat_matches("@MyChan", {"id": 1, "username": "mychan"})
    assert not chat_matches("", {"id": 1})


def test_title_message_in_channel_imports_into_library(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="bot1")
    from app.api.v1 import works as works_api
    from features.metadata_lookup import TitleMatch
    monkeypatch.setattr(works_api, "find_record_by_title", lambda session, *, account_id, title: TitleMatch(
        record=record("5001", title), identifier="5001", hit_count=1))
    tg = FakeTelegram()
    planner = Scripted(run("import", term="Insulin Resistance In Brain"), Plan(action="reply", say="已加入"))
    bot, agent = _bot(client, token, planner, tg)

    deliver(bot, agent, _post_update(1, "Insulin Resistance In Brain"))

    assert tg.texts() == ["▶ 做 import", "已加入"]
    assert all(m["chat_id"] == CHANNEL for m in tg.sent)
    listed = client.get("/api/v1/exe", params={"cmd": "ls"}, headers={"X-Api-Key": token}).json()["result"]
    assert [i["title"] for i in listed["items"]] == ["Insulin Resistance In Brain"]


def test_messages_from_other_chats_are_ignored(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="bot2")
    tg = FakeTelegram()
    planner = Scripted(run("ls"))        # 一旦被调用就会产出命令；白名单应该让它根本不被调用
    bot, agent = _bot(client, token, planner, tg)
    deliver(bot, agent, _post_update(1, "anything", chat_id="-100999"))
    deliver(bot, agent, _post_update(2, "anything", chat_id="42", key="message"))
    assert tg.sent == [] and len(planner.plans) == 1


def test_bots_own_messages_and_non_text_are_ignored(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="bot3")
    tg = FakeTelegram()
    bot, agent = _bot(client, token, Scripted(run("ls")), tg)
    update = _post_update(1, "hi")
    update["channel_post"]["from"] = {"is_bot": True}
    deliver(bot, agent, update)
    deliver(bot, agent, {"update_id": 2, "channel_post": {"chat": {"id": int(CHANNEL)}, "photo": []}})
    assert tg.sent == []


def test_irreversible_confirm_button_roundtrip_through_telegram_callbacks(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="bot4",
                              by_pmid={"1001": record("1001", "To Delete")})
    client.post("/api/v1/exe", params={"cmd": "import", "term": "1001"}, headers={"X-Api-Key": token})
    client.post("/api/v1/exe", params={"cmd": "rm", "q": "To Delete"}, headers={"X-Api-Key": token})
    tg = FakeTelegram()
    planner = Scripted(run("purge", q="To Delete", view="trash"), Plan(action="reply", say="已彻底删除"))
    bot, agent = _bot(client, token, planner, tg)

    deliver(bot, agent, _post_update(1, "把回收站里 To Delete 彻底删掉"))
    confirm = tg.sent[-1]
    assert "不可撤销" in confirm["text"]
    still = client.get("/api/v1/exe", params={"cmd": "ls", "view": "trash"}, headers={"X-Api-Key": token}).json()
    assert still["result"]["total"] == 1                    # 没点确认，库里没动

    button = confirm["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    callback = {"update_id": 2, "callback_query": {
        "id": "cb1", "data": button,
        "message": {"message_id": 9, "chat": {"id": int(CHANNEL)}}}}
    deliver(bot, agent, callback)
    gone = client.get("/api/v1/exe", params={"cmd": "ls", "view": "trash"}, headers={"X-Api-Key": token}).json()
    assert gone["result"]["total"] == 0
    assert tg.answered and tg.texts()[-1] == "已彻底删除"


def test_full_chat_flow_summary_lands_in_note_and_tags_apply(client, monkeypatch):
    token, url, _lib = setup(client, monkeypatch, username="bot5",
                             by_pmid={"1001": record("1001", "Baicalin and apoptosis")})
    headers = {"X-Api-Key": token}
    client.post("/api/v1/exe", params={"cmd": "import", "term": "1001"}, headers=headers)
    assert client.post("/settings/ai-profiles/create", data={
        "provider": "openai_compat", "name": "ai1", "model": "m", "api_key": "sk-test",
        "base_url": ""}).status_code == 200

    llm = iter([json.dumps({"answer": "概述回答"}), json.dumps({"answer": "机制回答"}),
                json.dumps({"summary": "聊了黄芩苷抗凋亡", "tags": ["apoptosis"]})])

    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": next(llm)}}]})

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: httpx.MockTransport(handler)
    try:
        tg = FakeTelegram()
        planner = Scripted(run("chat_start", term="1001", question="这篇讲啥"))
        bot, agent = _bot(client, token, planner, tg)
        deliver(bot, agent, _post_update(1, "聊聊 baicalin 那篇"))
        assert "已进入聊天" in tg.texts()[1] and tg.texts()[2] == "概述回答"
        deliver(bot, agent, _post_update(2, "机制呢"))
        assert tg.texts()[-1] == "机制回答"
        deliver(bot, agent, _post_update(3, "聊完了"))
    finally:
        client.app.dependency_overrides.pop(ai_llm_transport_dependency, None)

    final = tg.sent[-1]
    assert "聊了黄芩苷抗凋亡" in final["text"] and "已写入这篇文献的备注" in final["text"]
    note = client.get("/api/v1/exe", params={"cmd": "note", "term": "1001", "type": "pmid"},
                      headers=headers).json()["result"]["note"]
    assert "聊了黄芩苷抗凋亡" in note
    # 网页聊天页能看到这场会话
    page = client.get(f"{url}works/{_work_id(client, headers)}/chat").text
    assert "机制回答" in page

    tag_button = final["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    deliver(bot, agent, {"update_id": 4, "callback_query": {
        "id": "cb2", "data": tag_button, "message": {"message_id": 10, "chat": {"id": int(CHANNEL)}}}})
    tagged = client.get("/api/v1/exe", params={"cmd": "ls", "tag": "apoptosis"}, headers=headers).json()
    assert tagged["result"]["total"] == 1
    assert "已给《Baicalin and apoptosis》打上" in tg.texts()[-1]


def _work_id(client, headers):
    return client.get("/api/v1/exe", params={"cmd": "ls"}, headers=headers).json()["result"]["items"][0]["id"]


def test_replies_go_back_to_the_command_topic(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="bot6")
    tg = FakeTelegram()
    bot, agent = _bot(client, token, Scripted(Plan(action="reply", say="好")), tg, thread_id=77)
    update = _post_update(1, "hi", key="message")
    update["message"]["message_thread_id"] = 77
    deliver(bot, agent, update)
    assert tg.sent[-1]["message_thread_id"] == 77


def test_topic_whitelist_only_accepts_the_command_topic(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="bot7")
    tg = FakeTelegram()
    planner = Scripted(Plan(action="reply", say="好"))
    bot, agent = _bot(client, token, planner, tg, thread_id=5)
    for update_id, thread in ((1, 2), (2, None)):      # 推送话题 / General：都不理
        update = _post_update(update_id, "hi", key="message")
        if thread:
            update["message"]["message_thread_id"] = thread
        deliver(bot, agent, update)
    assert tg.sent == [] and len(planner.plans) == 1
    ok = _post_update(3, "hi", key="message")
    ok["message"]["message_thread_id"] = 5
    deliver(bot, agent, ok)
    assert tg.sent[-1]["message_thread_id"] == 5 and tg.texts() == ["好"]


def test_group_with_topics_chat_gets_its_own_telegram_topic_end_to_end(client, monkeypatch):
    """真路由 + 假 Telegram：建话题(createForumTopic)→在话题里聊→聊完关话题(closeForumTopic)。"""
    token, _url, _lib = setup(client, monkeypatch, username="bot8",
                              by_pmid={"1001": record("1001", "Baicalin and apoptosis")})
    headers = {"X-Api-Key": token}
    client.post("/api/v1/exe", params={"cmd": "import", "term": "1001"}, headers=headers)
    assert client.post("/settings/ai-profiles/create", data={
        "provider": "openai_compat", "name": "ai1", "model": "m", "api_key": "sk-test",
        "base_url": ""}).status_code == 200
    llm = iter([json.dumps({"answer": "回答一"}), json.dumps({"summary": "聊了抗凋亡", "tags": []})])
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: httpx.MockTransport(
        lambda request: httpx.Response(200, json={"choices": [{"message": {"content": next(llm)}}]}))
    methods = []

    class Tg(FakeTelegram):
        def __call__(self, request):
            methods.append(request.url.path.rsplit("/", 1)[-1])
            if methods[-1] == "createForumTopic":
                return httpx.Response(200, json={"ok": True, "result": {"message_thread_id": 321}})
            return super().__call__(request)

    tg = Tg()
    try:
        bot, agent = _bot(client, token, Scripted(run("chat_start", term="1001", question="讲啥")), tg, thread_id=5)
        start = _post_update(1, "聊聊 baicalin", key="message")
        start["message"]["message_thread_id"] = 5
        deliver(bot, agent, start)
        assert "createForumTopic" in methods and set(agent.chats) == {321}
        assert any(m["message_thread_id"] == 321 and "回答一" in m["text"] for m in tg.sent)

        bye = _post_update(2, "聊完了", key="message")
        bye["message"]["message_thread_id"] = 321
        deliver(bot, agent, bye)
    finally:
        client.app.dependency_overrides.pop(ai_llm_transport_dependency, None)
    assert methods[-1] == "closeForumTopic" or "closeForumTopic" in methods
    assert agent.chats == {}
    note = client.get("/api/v1/exe", params={"cmd": "note", "term": "1001", "type": "pmid"},
                      headers=headers).json()["result"]["note"]
    assert "聊了抗凋亡" in note
