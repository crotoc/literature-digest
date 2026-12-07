"""等 LLM 的时候不许攥着 SQLite 写事务——用文件库 + 另一条连接实打实地验。"""

import json
import sqlite3

import httpx
import pytest

from domain.chat_threads import ChatThreadNotFound, create_thread, delete_thread, list_messages
from domain.pdf_chunks import ChunkInput, index_work
from features.ai_chat import AiChatError, ask
from infra.db import Base, session_for_url

WORK_ID = 42


@pytest.fixture()
def file_db(tmp_path):
    path = tmp_path / "chat.sqlite3"
    with session_for_url(f"sqlite:///{path}") as session:
        Base.metadata.create_all(session.get_bind())
        with sqlite3.connect(path) as raw:
            raw.execute("CREATE TABLE probe (n INTEGER)")
        # 故意不 commit：调用方手里带着没提交的写（刚建的索引、刚开的会话）进 ask()
        index_work(session, WORK_ID, [
            ChunkInput(page=1, char_start=0, char_end=30, hash="a", text="baicalin reduces apoptosis"),
        ])
        thread = create_thread(session, work_id=WORK_ID, account_id=1)
        yield session, thread, path


def _write_from_elsewhere(path) -> None:
    other = sqlite3.connect(path, timeout=0.2)
    try:
        other.execute("INSERT INTO probe VALUES (1)")  # 有人攥着写事务就 database is locked
        other.commit()
    finally:
        other.close()


def _ask(session, thread, handler):
    return ask(
        session, thread, "what does baicalin do", provider="openai_compat", model="m", api_key="sk-test",
        transport=httpx.MockTransport(handler), resolve=lambda host: ["93.184.216.34"],
    )


def _ok(body: dict) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(body)}}]})


def test_others_can_write_while_both_llm_calls_are_in_progress(file_db):
    session, thread, path = file_db
    replies = [
        {"answer": None, "need_sections": [], "search_keywords": ["baicalin"]},
        {"answer": "回答"},
    ]
    seen = []

    def handler(request):
        _write_from_elsewhere(path)
        with sqlite3.connect(path) as raw:  # 用户消息这时已经落库，别处看得见
            seen.append(raw.execute("SELECT role FROM chat_messages").fetchall())
        return _ok(replies[len(seen) - 1])

    assert _ask(session, thread, handler).content == "回答"
    assert seen == [[("user",)], [("user",)]]


def test_llm_failure_keeps_the_user_message(file_db):
    session, thread, path = file_db

    def handler(request):
        _write_from_elsewhere(path)
        return httpx.Response(500)

    # 判断材料那一步失败走诚实兜底；回答那一步失败才抛 AiChatError
    assert _ask(session, thread, handler).role == "system"

    def answer_fails(request):
        body = json.loads(request.content)
        if "search_keywords" in json.dumps(body):
            return _ok({"answer": None, "need_sections": [], "search_keywords": ["baicalin"]})
        return httpx.Response(500)

    with pytest.raises(AiChatError):
        _ask(session, thread, answer_fails)
    session.rollback()
    assert [m.role for m in list_messages(session, thread.id)] == ["user", "system", "user"]


def test_thread_deleted_while_generating_gets_no_orphan_answer(file_db):
    session, thread, path = file_db

    def handler(request):
        with session_for_url(f"sqlite:///{path}") as other:
            delete_thread(other, thread.id, account_id=1)
            other.commit()
        return _ok({"answer": "晚到的回答"})

    with pytest.raises(ChatThreadNotFound):
        _ask(session, thread, handler)
    session.rollback()
    assert list_messages(session, thread.id) == []
