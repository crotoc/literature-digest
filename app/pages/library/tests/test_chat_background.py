"""面板发消息不等回答：占位、轮询、不许插问、超时、同步到 AI 控制、等模型时不锁库。"""


import re
import sqlite3
from datetime import timedelta
from types import SimpleNamespace

import httpx

from app.pages.library import routes_chat
from app.shell import work_chat
from app.shell.deps import ai_llm_transport as ai_llm_transport_dependency
from app.shell.deps import db as db_dependency
from domain.ai_control import list_messages as list_room_messages
from domain.ai_control import list_rooms
from domain.chat_threads import create_thread, list_messages
from infra.db import Base, bind_test_tenant, session_for_url

from .test_chat import _answer_transport, _chat_thread, _create_ai_profile, _register


def _session(client):
    return bind_test_tenant(next(client.app.dependency_overrides[db_dependency]()))


def _poll_url(post_url: str, html: str) -> str:
    """像 chat.js 那样：问面板上最后一条消息之后有什么。"""
    last = re.findall(r'data-chat-id="(\d+)"', html)[-1]
    return post_url.removesuffix("/messages") + f"/reply?after={last}&waiting=1"


def _setup(client, name, *, hold=True, monkeypatch=None):
    """建好会话 + AI 连接。`hold`：后台任务只记下来不跑，停在「生成中」。"""
    _register(client, username=name, email=f"{name}@example.org")
    library_url, work_id, thread_id = _chat_thread(client)
    _create_ai_profile(client)
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _answer_transport("后台答案")
    held = []
    if hold:
        monkeypatch.setattr(routes_chat, "generate_reply", lambda *a, **kw: held.append((a, kw)))
    base = f"{library_url}works/{work_id}/chat"
    return base, thread_id, f"{base}/threads/{thread_id}/messages", held


def _run(held):
    args, kwargs = held.pop()
    work_chat.generate_reply(*args, **kwargs)


def test_pending_then_answer_and_both_reach_the_ai_control_room(client, monkeypatch):
    base, thread_id, post_url, held = _setup(client, "bg1", monkeypatch=monkeypatch)

    sent = client.post(f"{post_url}?partial=1", data={"question": "第一问"})
    poll_url = _poll_url(post_url, sent.text)
    assert client.get(poll_url).status_code == 204
    # 关掉抽屉/换了会话再回来：面板上仍是占位，发送按钮禁用并说明原因
    panel = client.get(f"{base}?thread_id={thread_id}&panel=1").text
    assert "思考中" in panel and "disabled>↑" in panel and "上一个问题还在生成回答" in panel

    session = _session(client)
    [room] = list_rooms(session, account_id=1)
    assert [m.body for m in list_room_messages(session, account_id=1, room_id=room.id)] == ["第一问"]
    assert room.title == "💬 第一问"

    _run(held)
    assert "后台答案" in client.get(poll_url).text
    after = client.get(f"{base}?thread_id={thread_id}&panel=1").text
    assert "后台答案" in after and "data-chat-poll" not in after and "disabled>↑" not in after
    bodies = [m.body for m in list_room_messages(_session(client), account_id=1, room_id=room.id)]
    assert bodies == ["第一问", "后台答案"]


def test_second_question_is_refused_while_one_is_pending(client, monkeypatch):
    _base, thread_id, post_url, held = _setup(client, "bg2", monkeypatch=monkeypatch)
    client.post(post_url, data={"question": "第一问"})  # 没有 JS 的表单提交照样能用

    js = client.post(f"{post_url}?partial=1", data={"question": "插一句"})
    assert js.status_code == 200 and 'data-chat-rejected="插一句"' in js.text
    plain = client.post(post_url, data={"question": "插一句"})
    assert plain.status_code == 409 and "没有发送" in plain.text and ">插一句</textarea>" in plain.text

    assert [m.content for m in list_messages(_session(client), thread_id)] == ["第一问"]
    assert len(held) == 1


def test_a_question_lost_to_a_restart_times_out_instead_of_pending_forever(client, monkeypatch):
    base, thread_id, post_url, held = _setup(client, "bg3", monkeypatch=monkeypatch)
    poll_url = _poll_url(post_url, client.post(f"{post_url}?partial=1", data={"question": "丢了的问题"}).text)
    held.clear()  # 服务重启：后台任务没了
    monkeypatch.setattr(work_chat, "PENDING_TIMEOUT", timedelta(0))

    reply = client.get(poll_url)
    assert reply.status_code == 200 and "没有等到回答" in reply.text and "data-chat-poll" not in reply.text
    assert "没有等到回答" in client.get(f"{base}?thread_id={thread_id}").text

    client.post(post_url, data={"question": "再问一次"})
    assert [m.role for m in list_messages(_session(client), thread_id)] == ["user", "system", "user"]


def test_llm_failure_and_crash_end_the_pending_state(client, monkeypatch):
    _base, thread_id, post_url, _held = _setup(client, "bg4", hold=False)
    client.app.dependency_overrides[ai_llm_transport_dependency] = (
        lambda: httpx.MockTransport(lambda request: httpx.Response(500))
    )
    client.post(post_url, data={"question": "会失败的问题"})
    failed = list_messages(_session(client), thread_id)
    assert [m.role for m in failed] == ["user", "system"] and "调用 LLM 失败" in failed[1].content

    def crash(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(work_chat, "ask", crash)
    client.post(post_url, data={"question": "会崩的问题"})
    last = list_messages(_session(client), thread_id)[-1]
    assert (last.role, last.content) == ("system", work_chat.CRASH_MESSAGE)


def test_chat_turn_does_not_lock_the_database_while_waiting(tmp_path, monkeypatch):
    """REST `chat` 命令和机器人走的同步入口。"""
    path = tmp_path / "turn.sqlite3"
    monkeypatch.setattr(work_chat, "default_ai_profile_id", lambda session, account_id: 1)
    monkeypatch.setattr(
        work_chat, "resolve_ai_profile", lambda session, cid: ("openai_compat", "m", None, "sk-test"))
    monkeypatch.setattr(work_chat, "ensure_indexed", lambda session, work_id, store: False)
    work = SimpleNamespace(id=1, title="T", authors=[], container_title=None, year=None, abstract=None)
    wrote = []

    def handler(request):
        other = sqlite3.connect(path, timeout=0.2)
        other.execute("CREATE TABLE probe (n INTEGER)")
        other.commit()
        other.close()
        wrote.append(True)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"answer": "好"}'}}]})

    with session_for_url(f"sqlite:///{path}") as session:
        Base.metadata.create_all(session.get_bind())
        thread = create_thread(session, work_id=1, account_id=1)  # 像 REST 那样：开了会话还没提交
        new = work_chat.chat_turn(
            session, 1, work, thread, "问", store=None,
            transport=httpx.MockTransport(handler), resolve=lambda host: ["93.184.216.34"],
        )
    assert wrote and [(m.role, m.content) for m in new] == [("user", "问"), ("assistant", "好")]
