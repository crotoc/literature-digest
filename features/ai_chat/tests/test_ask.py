import json

import httpx
import pytest

from domain.chat_threads import append_message
from domain.pdf_chunks import ChunkInput, index_work
from features.ai_chat import NO_HITS_MESSAGE, ask

API_KEY = "sk-test"
_FAKE_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731


def _answer_transport(text: str, *, captured: dict | None = None):
    content = json.dumps({"answer": text})

    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def _boom_transport():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("这条分支不该发任何 LLM 请求")

    return httpx.MockTransport(handler)


def _sequential_transport(*json_bodies: str, captured_bodies: list | None = None):
    """选中了章节/关键词/全文时要发第二次请求（真正回答）——按顺序各自回
    不同的 JSON。多发一次就 `IndexError`，比"静默回最后一条"更早暴露
    "调用次数不对"这类 bug。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if captured_bodies is not None:
            captured_bodies.append(json.loads(request.content))
        content = json_bodies[calls["n"]]
        calls["n"] += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def _outline_json(
    *, answer=None, need_full_text=False, need_sections=None, search_keywords=None
) -> str:
    return json.dumps({
        "answer": answer, "need_full_text": need_full_text,
        "need_sections": need_sections or [], "search_keywords": search_keywords or [],
    })


def _answer_json(text: str) -> str:
    return json.dumps({"answer": text})


def _ask(db, thread, question, *, transport, **kwargs):
    return ask(
        db, thread, question,
        provider="openai_compat", model="gpt-4o-mini", api_key=API_KEY,
        transport=transport, resolve=_FAKE_RESOLVE, **kwargs,
    )


# ── AI 判断该怎么找材料：目录直接答 / 全文 / 章节 / 关键词 ─────────────────


def test_need_full_text_sends_every_page_not_just_a_sample(db):
    """曾经把材料截断到固定条数，长文章后半段会被悄悄漏发——这里用 20 个
    跨页的块验证 `need_full_text` 不会再截断。"""
    from domain.chat_threads import create_thread

    work_id = 999
    chunks = [
        ChunkInput(page=i, char_start=0, char_end=20, hash=f"h{i}", text=f"marker page {i} content")
        for i in range(1, 21)
    ]
    index_work(db, work_id, chunks)
    thread = create_thread(db, work_id=work_id, account_id=1)

    captured: list = []
    transport = _sequential_transport(
        _outline_json(need_full_text=True), _answer_json("答案"), captured_bodies=captured
    )
    _ask(db, thread, "总结一下", transport=transport)

    final_content = captured[1]["messages"][-1]["content"]
    for i in range(1, 21):
        assert f"marker page {i} content" in final_content


def test_need_sections_fetches_the_whole_section_not_a_sample(db):
    """同样验证不截断，但走的是"只要某一节"这条路——节本身可以有很多块。"""
    from domain.chat_threads import create_thread

    work_id = 998
    chunks = [
        ChunkInput(
            page=1, char_start=i * 10, char_end=i * 10 + 10, hash=f"r{i}",
            text=f"results chunk {i}", section="results",
        )
        for i in range(30)
    ]
    index_work(db, work_id, chunks)
    thread = create_thread(db, work_id=work_id, account_id=1)

    captured: list = []
    transport = _sequential_transport(
        _outline_json(need_sections=["results"]), _answer_json("答案"), captured_bodies=captured
    )
    _ask(db, thread, "results 里有哪些小标题", transport=transport)

    final_content = captured[1]["messages"][-1]["content"]
    for i in range(30):
        assert f"results chunk {i}" in final_content


def test_search_keywords_uses_an_ai_chosen_term_not_the_users_wording(db, thread):
    transport = _sequential_transport(
        _outline_json(search_keywords=["baicalin"]),
        _answer_json("baicalin 能降低细胞凋亡（见第3页）。"),
    )

    result = _ask(db, thread, "what does baicalin do", transport=transport)

    assert result.role == "assistant"
    assert result.citations == [{"page": 3, "snippet": "baicalin reduces apoptosis in cells"}]


def test_outline_reaction_failure_is_not_fatal(db, sectioned_thread):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid api key"})

    result = _ask(db, sectioned_thread, "zebra", transport=httpx.MockTransport(handler))

    assert result.role == "system"
    assert result.content == NO_HITS_MESSAGE


# ── 没有材料：没有全文索引、也没有元信息 ───────────────────────────────────


def test_metadata_only_when_has_full_text_is_false(db, thread):
    """`thread` 这篇其实有索引过的块，但 `has_full_text=False` 是调用方
    说"这篇没有主 PDF"——不该去碰那些块，只用元信息。"""
    captured: dict = {}
    _ask(
        db, thread, "what does baicalin do",
        transport=_answer_transport("答案", captured=captured),
        has_full_text=False, work_context="标题：占位",
    )
    sent = " ".join(m["content"] for m in captured["body"]["messages"][1:])
    assert "baicalin reduces apoptosis in cells" not in sent
    assert "占位" in sent


# ── 多轮历史：截断 + 过滤 system 消息 ──────────────────────────────────────


def test_multi_turn_llm_failure_is_retried_with_flattened_history(db, thread, indexed_work):
    """真实 DeepSeek 在多轮（历史里有 assistant 回答）时会偶发输出空白导致解析失败；
    重试改用压平历史的单条 user 消息。这里模拟：多条消息的请求一律失败，单条消息才成功。"""
    append_message(db, thread.id, role="user", content="第一问")
    append_message(db, thread.id, role="assistant", content="第一答")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        non_system = [m for m in messages if m["role"] != "system"]
        seen.append(len(non_system))
        if len(non_system) > 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": "   "}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"answer": "第二答"})}}]})

    reply = ask(db, thread, "第二问", provider="openai_compat", model="m", api_key=API_KEY,
                base_url="https://llm.example/v1", has_full_text=False,
                work_context="标题：T", transport=httpx.MockTransport(handler), resolve=_FAKE_RESOLVE)
    assert reply.role == "assistant" and reply.content == "第二答"
    assert seen[0] > 1 and seen[-1] == 1           # 第一次多轮失败，重试是压平的单条


# ── 全文状态：告诉模型有全文 / 问「有没有全文」/ 旧的「没有全文」回答 ──────────


@pytest.mark.parametrize(
    "question",
    [
        "Do you have fulltext?", "do you have the full text now", "Can you read the PDF?",
        "Is the full text available?", "有全文吗？", "你现在能看到全文了吗", "这篇有没有全文",
        "全文索引好了吗", "能读到PDF吗",
    ],
)
def test_availability_question_is_answered_from_the_index_without_llm(db, sectioned_thread, question):
    result = _ask(db, sectioned_thread, question, transport=_boom_transport())

    assert result.role == "assistant"
    assert result.content.startswith(("Yes.", "有。"))
    assert "3" in result.content and "methods" in result.content
