"""AI 聊文献（⑥）路由层：路由接线、归属校验（会话私有）、模板渲染。

业务逻辑（检索/LLM 调用/FTS5 安全查询/多轮历史）已经在 `domain/chat_threads`
和 `features/ai_chat` 的测试里钉过，这里只钉"这一层接对了没有"——和
`app/pages/library/tests/test_library.py` 对 AI 点评/打标签的测试同一个
分工。
"""


import json
import re

import httpx
import pytest

from app.shell.deps import ai_llm_transport as ai_llm_transport_dependency
from app.shell.deps import blob_store as blob_store_dependency
from app.shell.deps import db as db_dependency
from domain.attachments import create_attachment
from domain.pdf_chunks import list_chunks_for_work
from features.annotating import get_work_note
from infra.db import bind_test_tenant

PASSWORD = "correct-horse-battery-staple"


def _register(client, *, username, email):
    return client.post(
        "/register",
        data={"username": username, "email": email, "password": PASSWORD, "confirm_password": PASSWORD},
    )


def _import_sample(client, *, title="A Sample Paper", abstract=None) -> int:
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    raw_text = f"TY  - JOUR\nTI  - {title}\nPY  - 2020///\n"
    if abstract:
        raw_text += f"AB  - {abstract}\n"
    raw_text += "ER  -\n"
    r = client.post(f"{library_url}import", data={"format": "ris", "raw_text": raw_text})
    match = re.search(r"work_id=(\d+)", r.text)
    assert match is not None, r.text
    return int(match.group(1))


def _library_url(client) -> str:
    return str(client.get("/library").url).replace("http://testserver", "")


def _library_id(client) -> int:
    url = str(client.get("/library").url).rstrip("/")
    return int(url.rpartition("-")[2])


def _create_ai_profile(client, *, api_key="sk-test"):
    return client.post(
        "/settings/ai-profiles/create",
        data={
            "provider": "openai_compat", "name": "ai1", "model": "gpt-4o-mini",
            "api_key": api_key, "base_url": "",
        },
    )


def _answer_transport(text: str):
    content = json.dumps({"answer": text})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def _summary_transport(summary: str, tags: list[str] | None = None):
    content = json.dumps({"summary": summary, "tags": tags or []})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def _make_pdf(text: str) -> bytes:
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents 5 0 R >>"
        ),
    ]
    content = f"BT /F1 24 Tf 72 720 Td ({text}) Tj ET\n".encode("ascii")
    objects.append(b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"endstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, payload in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode("ascii") + payload + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode("ascii")
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode("ascii")
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n".encode("ascii")
    out += f"startxref\n{xref_at}\n%%EOF\n".encode("ascii")
    return bytes(out)


def _attach_main_pdf(client, *, library_id, work_id, text="gene expression pathway analysis"):
    """直接挂一个真实能被 `caps/pdftext` 解析的主 PDF——绕开上传表单，
    和 `features/pdf_index` 自己的测试同一个做法：这里要测的是路由层的
    归属校验/编排，不是上传流程本身。"""
    store = client.app.dependency_overrides[blob_store_dependency]()
    digest = store.put(_make_pdf(text)).digest
    gen = client.app.dependency_overrides[db_dependency]()
    session = next(gen)
    bind_test_tenant(session)
    try:
        create_attachment(
            session, library_id=library_id, work_id=work_id, filename="paper.pdf",
            digest=digest, size=len(_make_pdf(text)), role="main", content_type="application/pdf",
        )
        session.commit()
    finally:
        gen.close()


# ── 登录/归属 ─────────────────────────────────────────────────────────────


def test_chat_page_404s_for_a_work_from_another_library(client):
    _register(client, username="chat1", email="chat1@example.org")
    library_url = _library_url(client)
    work_id = _import_sample(client)

    _register(client, username="chat2", email="chat2@example.org")
    other_library_url = _library_url(client)
    assert other_library_url != library_url

    response = client.get(f"{other_library_url}works/{work_id}/chat")
    assert response.status_code == 404


# ── 没有主 PDF：退回标题/摘要，不整个挡掉 ──────────────────────────────────


def test_chat_without_main_pdf_answers_from_title_and_abstract(client):
    _register(client, username="chat3b", email="chat3b@example.org")
    library_url = _library_url(client)
    work_id = _import_sample(client, title="Baicalin review", abstract="黄芩素能降低细胞凋亡")
    _create_ai_profile(client)

    created = client.post(f"{library_url}works/{work_id}/chat/threads")
    thread_id = int(re.search(r"thread_id=(\d+)", str(created.url)).group(1))

    captured: dict = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        content = json.dumps({"answer": "根据标题和摘要来看，讲的是黄芩素的作用"})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: httpx.MockTransport(handler)

    response = client.post(
        f"{library_url}works/{work_id}/chat/threads/{thread_id}/messages",
        data={"question": "这篇讲了什么"},
    )
    assert response.status_code == 200
    assert "根据标题和摘要来看" in response.text
    sent = [m["content"] for m in captured["body"]["messages"]]
    assert any("Baicalin review" in c for c in sent)
    assert "来源：" not in response.text  # 没有检索，citations 恒为空，不该出现引用行


# ── 有主 PDF：自动索引 + 新建会话 + 发消息 ─────────────────────────────────


def test_create_thread_then_post_a_message_gets_an_answer(client):
    _register(client, username="chat5", email="chat5@example.org")
    library_id = _library_id(client)
    library_url = _library_url(client)
    work_id = _import_sample(client)
    _attach_main_pdf(client, library_id=library_id, work_id=work_id, text="baicalin reduces apoptosis")
    _create_ai_profile(client)

    created = client.post(f"{library_url}works/{work_id}/chat/threads")
    assert created.status_code == 200  # TestClient 默认跟随重定向
    thread_id = int(re.search(r"thread_id=(\d+)", str(created.url)).group(1))

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _answer_transport(
        "baicalin 能降低细胞凋亡（见第1页）。"
    )

    response = client.post(
        f"{library_url}works/{work_id}/chat/threads/{thread_id}/messages",
        data={"question": "what does baicalin do"},
    )
    assert response.status_code == 200
    assert "baicalin" in response.text
    assert "第1页" in response.text
    assert "data-chat-download" in response.text  # 助手回答能下载为 .md


# ── 结束对话 ──────────────────────────────────────────────────────────────


def test_end_chat_summarizes_and_writes_a_note(client):
    _register(client, username="chatend2", email="chatend2@example.org")
    library_url = _library_url(client)
    work_id = _import_sample(client)
    _create_ai_profile(client)

    created = client.post(f"{library_url}works/{work_id}/chat/threads")
    thread_id = int(re.search(r"thread_id=(\d+)", str(created.url)).group(1))

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _answer_transport("答案")
    client.post(
        f"{library_url}works/{work_id}/chat/threads/{thread_id}/messages",
        data={"question": "这篇讲了什么"},
    )

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _summary_transport(
        "讨论了这篇的主要内容", tags=["foo", "bar"]
    )
    response = client.post(f"{library_url}works/{work_id}/chat/threads/{thread_id}/end")
    assert response.status_code == 200
    # 面板里留一条消息提醒已经存下来了，不是一次性弹窗
    assert "已总结并存入" in response.text and "讨论了这篇的主要内容" in response.text
    assert "foo" in response.text and "bar" in response.text

    gen = client.app.dependency_overrides[db_dependency]()
    session = next(gen)
    bind_test_tenant(session)
    try:
        note = get_work_note(session, work_id)
        assert note is not None and "讨论了这篇的主要内容" in note.content
        assert f"会话 #{thread_id}" in note.content
    finally:
        gen.close()


# ── 改名会话 ──────────────────────────────────────────────────────────────


def test_rename_thread_overrides_the_derived_label(client):
    _register(client, username="chat11", email="chat11@example.org")
    library_id = _library_id(client)
    library_url = _library_url(client)
    work_id = _import_sample(client)
    _attach_main_pdf(client, library_id=library_id, work_id=work_id)
    _create_ai_profile(client)

    created = client.post(f"{library_url}works/{work_id}/chat/threads")
    thread_id = int(re.search(r"thread_id=(\d+)", str(created.url)).group(1))
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _answer_transport("答案")
    client.post(
        f"{library_url}works/{work_id}/chat/threads/{thread_id}/messages",
        data={"question": "what does baicalin do"},
    )

    response = client.post(
        f"{library_url}works/{work_id}/chat/threads/{thread_id}/rename",
        data={"title": "关于黄芩素的讨论"},
    )
    assert response.status_code == 200
    assert "关于黄芩素的讨论" in response.text


# ── 删除会话 ──────────────────────────────────────────────────────────────


def test_delete_thread_removes_it_from_the_sidebar(client):
    _register(client, username="chat8", email="chat8@example.org")
    library_id = _library_id(client)
    library_url = _library_url(client)
    work_id = _import_sample(client)
    _attach_main_pdf(client, library_id=library_id, work_id=work_id)

    created = client.post(f"{library_url}works/{work_id}/chat/threads")
    thread_id = int(re.search(r"thread_id=(\d+)", str(created.url)).group(1))

    response = client.post(f"{library_url}works/{work_id}/chat/threads/{thread_id}/delete")
    assert response.status_code == 200
    assert "还没有会话" in response.text


# ── 转到 Telegram 继续聊 ────────────────────────────────────────────────

def _chat_thread(client):
    library_url = _library_url(client)
    work_id = _import_sample(client)
    created = client.post(f"{library_url}works/{work_id}/chat/threads")
    thread_id = int(re.search(r"thread_id=(\d+)", str(created.url)).group(1))
    return library_url, work_id, thread_id


def _telegram_on(monkeypatch, *, rooms=True):
    from app.bot.config import MirrorTarget
    from app.pages.library import routes_chat
    monkeypatch.setattr(routes_chat, "mirror_target", lambda session, account_id: MirrorTarget(3, rooms))


def test_handoff_opens_one_mirrored_room_bound_to_the_thread_and_is_idempotent(client, monkeypatch):
    from domain.ai_control import list_messages, list_rooms
    _register(client, username="ho2", email="ho2@example.org")
    library_url, work_id, thread_id = _chat_thread(client)
    _telegram_on(monkeypatch)
    first = client.post(f"{library_url}works/{work_id}/chat/threads/{thread_id}/to-ai-control",
                        follow_redirects=False)
    assert first.status_code == 303 and first.headers["location"].startswith("/ai?room=")
    session = next(client.app.dependency_overrides[db_dependency]())
    bind_test_tenant(session)
    rooms = list_rooms(session, account_id=1)
    assert [(r.chat_thread_id, r.telegram_state) for r in rooms] == [(thread_id, "pending")]
    welcome = list_messages(session, account_id=1, room_id=rooms[0].id)
    assert len(welcome) == 1 and "已从文献库转到这里继续" in welcome[0].body
    second = client.post(f"{library_url}works/{work_id}/chat/threads/{thread_id}/to-ai-control",
                         follow_redirects=False)
    assert second.headers["location"] == first.headers["location"]       # 再点不会再开一个
    assert len(list_rooms(session, account_id=1)) == 1


def test_handoff_to_ai_control_works_without_telegram_and_checks_ownership(client, monkeypatch):
    from domain.ai_control import list_rooms
    _register(client, username="ho3", email="ho3@example.org")
    library_url, work_id, thread_id = _chat_thread(client)
    opened = client.post(f"{library_url}works/{work_id}/chat/threads/{thread_id}/to-ai-control",
                         follow_redirects=False)
    assert opened.status_code == 303 and opened.headers["location"].startswith("/ai?room=")
    session = _session(client)
    [room] = list_rooms(session, account_id=1)
    assert room.chat_thread_id == thread_id and room.telegram_state == "off"   # 没配 Telegram：本地会话照样开

    missing = client.post(f"{library_url}works/{work_id}/chat/threads/99999/to-ai-control")
    assert missing.status_code == 404
    client.cookies.clear()
    anon = client.post(f"{library_url}works/{work_id}/chat/threads/{thread_id}/to-ai-control",
                       follow_redirects=False)
    assert anon.headers["location"] == "/login"


# ── 一份历史、三个窗口：面板里的聊天同步进 AI 控制/Telegram ─────────────────────


def _talk_in_panel(client, text):
    """建好文献+PDF+AI 连接，在面板里聊一句，返回 (library_url, work_id, thread_id, session)。"""
    library_id = _library_id(client)
    library_url = _library_url(client)
    work_id = _import_sample(client)
    _attach_main_pdf(client, library_id=library_id, work_id=work_id)
    _create_ai_profile(client)
    created = client.post(f"{library_url}works/{work_id}/chat/threads")
    thread_id = int(re.search(r"thread_id=(\d+)", str(created.url)).group(1))
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _answer_transport("答案一")
    client.post(f"{library_url}works/{work_id}/chat/threads/{thread_id}/messages", data={"question": text})
    return library_url, work_id, thread_id, _session(client)


def test_deleting_the_ai_control_room_deletes_the_shared_chat_too(client):
    from domain.ai_control import list_rooms
    from domain.chat_threads import ChatThreadNotFound, get_thread
    _register(client, username="sy4", email="sy4@example.org")
    _lib, _work, thread_id, session = _talk_in_panel(client, "q")
    [room] = list_rooms(session, account_id=1)
    assert client.post(f"/ai/rooms/{room.id}/delete").status_code == 200
    with pytest.raises(ChatThreadNotFound):
        get_thread(session, thread_id, account_id=1)


# ── 索引状态 / 重建索引 / 换了主 PDF ───────────────────────────────────────


def _session(client):
    return bind_test_tenant(next(client.app.dependency_overrides[db_dependency]()))


def _attach_main_bytes(client, *, library_id, work_id, data: bytes, content_type="application/pdf"):
    digest = client.app.dependency_overrides[blob_store_dependency]().put(data).digest
    session = _session(client)
    create_attachment(
        session, library_id=library_id, work_id=work_id, filename="paper.pdf",
        digest=digest, size=len(data), role="main", content_type=content_type,
    )
    session.commit()


def _indexed_text(client, work_id) -> str:
    return " ".join(c.text for c in list_chunks_for_work(_session(client), work_id))


def _paper(client, name):
    _register(client, username=name, email=f"{name}@example.org")
    return _library_id(client), _library_url(client), _import_sample(client)


def test_a_newer_main_pdf_is_reindexed_automatically(client):
    library_id, library_url, work_id = _paper(client, "ri5")
    _attach_main_pdf(client, library_id=library_id, work_id=work_id, text="old version")
    client.get(f"{library_url}works/{work_id}/chat")
    assert "old version" in _indexed_text(client, work_id)

    _attach_main_pdf(client, library_id=library_id, work_id=work_id, text="new version")
    client.get(f"{library_url}works/{work_id}/chat")

    assert "new version" in _indexed_text(client, work_id)
    assert "old version" not in _indexed_text(client, work_id)


def test_a_broken_newer_main_pdf_keeps_the_old_index_and_says_so(client):
    library_id, library_url, work_id = _paper(client, "ri6")
    _attach_main_pdf(client, library_id=library_id, work_id=work_id, text="old version")
    client.get(f"{library_url}works/{work_id}/chat")
    _attach_main_bytes(client, library_id=library_id, work_id=work_id, data=b"<html></html>")

    response = client.get(f"{library_url}works/{work_id}/chat")

    assert response.status_code == 200
    assert "现在用的还是旧索引" in response.text
    assert "old version" in _indexed_text(client, work_id)


def test_old_thread_sees_the_full_text_once_the_pdf_arrives(client):
    """用户报的那个场景：先聊（没 PDF）→ 下载全文 → 回同一个会话问有没有全文。"""
    library_id, library_url, work_id = _paper(client, "ri7")
    _create_ai_profile(client)
    created = client.post(f"{library_url}works/{work_id}/chat/threads")
    thread_id = int(re.search(r"thread_id=(\d+)", str(created.url)).group(1))
    url = f"{library_url}works/{work_id}/chat/threads/{thread_id}/messages"
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _answer_transport(
        "根据标题和摘要来看……"
    )
    client.post(url, data={"question": "这篇讲了什么"})

    _attach_main_pdf(client, library_id=library_id, work_id=work_id)
    response = client.post(url, data={"question": "Do you have fulltext?"})

    assert "Yes. The full-text PDF is indexed" in response.text
