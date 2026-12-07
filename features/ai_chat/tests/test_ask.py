import json

import httpx
import pytest

from domain.chat_threads import append_message, list_messages
from domain.pdf_chunks import ChunkInput, index_work
from features.ai_chat import NO_CONTEXT_MESSAGE, NO_HITS_MESSAGE, ask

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


# ── AI 判断都帮不上忙：诚实兜底，判断这一步已经调了一次 LLM ────────────────


def test_no_hits_when_ai_finds_nothing_useful(db, thread):
    transport = _sequential_transport(_outline_json())

    result = _ask(db, thread, "zebra migration patterns", transport=transport)

    assert result.role == "system"
    assert result.content == NO_HITS_MESSAGE
    assert result.citations == []


def test_no_hits_still_records_the_users_question(db, thread):
    transport = _sequential_transport(_outline_json())
    _ask(db, thread, "zebra migration patterns", transport=transport)
    messages = list_messages(db, thread.id)
    assert [m.role for m in messages] == ["user", "system"]


# ── AI 判断该怎么找材料：目录直接答 / 全文 / 章节 / 关键词 ─────────────────


def test_outline_direct_answer_skips_fetching_anything(db, sectioned_thread):
    transport = _sequential_transport(_outline_json(answer="这篇分三部分：introduction、methods、results。"))

    result = _ask(db, sectioned_thread, "这篇大概分几个部分", transport=transport)

    assert result.role == "assistant"
    assert "introduction" in result.content
    assert result.citations == []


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


def test_need_sections_fetches_a_single_section(db, sectioned_thread):
    transport = _sequential_transport(
        _outline_json(need_sections=["methods"]), _answer_json("用了配对 t 检验（见第2页）。")
    )

    result = _ask(db, sectioned_thread, "what statistical analysis did they use", transport=transport)

    assert result.role == "assistant"
    assert "t 检验" in result.content
    methods_text = "cells were treated with baicalin for twenty four hours"
    assert result.citations == [{"page": 2, "snippet": methods_text[:200]}]


def test_need_sections_can_list_several_at_once(db, sectioned_thread):
    transport = _sequential_transport(
        _outline_json(need_sections=["introduction", "methods", "results"]),
        _answer_json("全文讲的是 baicalin 对细胞凋亡的影响。"),
    )

    result = _ask(db, sectioned_thread, "总结一下这篇文章", transport=transport)

    assert result.role == "assistant"
    assert len(result.citations) == 3


def test_search_keywords_uses_an_ai_chosen_term_not_the_users_wording(db, thread):
    transport = _sequential_transport(
        _outline_json(search_keywords=["baicalin"]),
        _answer_json("baicalin 能降低细胞凋亡（见第3页）。"),
    )

    result = _ask(db, thread, "what does baicalin do", transport=transport)

    assert result.role == "assistant"
    assert result.citations == [{"page": 3, "snippet": "baicalin reduces apoptosis in cells"}]


def test_search_keywords_works_even_without_any_recognized_sections(db, thread):
    """`thread`/`indexed_work` 没有 section——关键词这条路不依赖章节结构，
    没识别出任何章节的论文也能用它找到材料。"""
    transport = _sequential_transport(
        _outline_json(search_keywords=["baicalin", "apoptosis"]), _answer_json("答案")
    )

    result = _ask(db, thread, "what does baicalin do", transport=transport)

    assert result.role == "assistant"
    assert len(result.citations) == 1


def test_need_sections_and_search_keywords_can_combine(db, sectioned_thread):
    captured: list = []
    transport = _sequential_transport(
        _outline_json(need_sections=["methods"], search_keywords=["baicalin"]),
        _answer_json("答案"),
        captured_bodies=captured,
    )

    result = _ask(db, sectioned_thread, "方法部分提到的 baicalin 处理时长是多久", transport=transport)

    assert result.role == "assistant"
    assert len(result.citations) == 2  # 1 个章节块 + 1 个关键词命中
    final_content = captured[1]["messages"][-1]["content"]
    assert "这节的原文" in final_content
    assert "按关键词检索到的片段" in final_content


def test_hallucinated_section_name_is_not_fetched(db, sectioned_thread):
    transport = _sequential_transport(_outline_json(need_sections=["statistics"]))

    result = _ask(db, sectioned_thread, "what statistical analysis did they use", transport=transport)

    assert result.role == "system"
    assert result.content == NO_HITS_MESSAGE


def test_outline_reaction_failure_is_not_fatal(db, sectioned_thread):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid api key"})

    result = _ask(db, sectioned_thread, "zebra", transport=httpx.MockTransport(handler))

    assert result.role == "system"
    assert result.content == NO_HITS_MESSAGE


# ── 元信息：标题/作者/期刊/年份/摘要，随时都带上 ───────────────────────────


def test_work_context_is_included_in_the_outline_call(db, thread):
    captured: list = []
    transport = _sequential_transport(
        _outline_json(search_keywords=["baicalin"]), _answer_json("答案"), captured_bodies=captured
    )

    _ask(
        db, thread, "what does baicalin do", transport=transport,
        work_context="标题：Baicalin review\n年份：2020",
    )

    first_call_content = captured[0]["messages"][-1]["content"]
    assert "Baicalin review" in first_call_content


def test_outline_can_answer_directly_from_work_context(db, thread):
    transport = _sequential_transport(_outline_json(answer="这篇发表于 2020 年。"))

    result = _ask(
        db, thread, "这篇论文哪年发表的", transport=transport,
        work_context="标题：Baicalin review\n年份：2020",
    )

    assert result.role == "assistant"
    assert "2020" in result.content


def test_work_context_is_prepended_to_the_final_answer_material(db, thread):
    captured: list = []
    transport = _sequential_transport(
        _outline_json(search_keywords=["baicalin"]), _answer_json("答案"), captured_bodies=captured
    )

    _ask(
        db, thread, "what does baicalin do", transport=transport,
        work_context="标题：Baicalin review\n年份：2020",
    )

    final_content = captured[1]["messages"][-1]["content"]
    assert "这篇文献的元信息" in final_content
    assert "Baicalin review" in final_content


# ── 没有材料：没有全文索引、也没有元信息 ───────────────────────────────────


def test_no_context_message_when_nothing_available(db, thread):
    result = _ask(
        db, thread, "随便问点什么",
        transport=_boom_transport(), has_full_text=False, work_context=None,
    )

    assert result.role == "system"
    assert result.content == NO_CONTEXT_MESSAGE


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


def test_history_excludes_system_messages(db, thread):
    append_message(db, thread.id, role="user", content="第一个问题")
    append_message(db, thread.id, role="system", content=NO_CONTEXT_MESSAGE)

    captured: list = []
    transport = _sequential_transport(_outline_json(answer="答案"), captured_bodies=captured)
    result = _ask(db, thread, "what does baicalin do", transport=transport)

    sent_messages = captured[0]["messages"][1:]
    assert NO_CONTEXT_MESSAGE not in [m["content"] for m in sent_messages]
    assert {"role": "user", "content": "第一个问题"} in sent_messages
    assert result.role == "assistant"


def test_history_is_truncated_to_recent_turns(db, thread):
    for i in range(5):
        append_message(db, thread.id, role="user", content=f"问题{i}")
        append_message(db, thread.id, role="assistant", content=f"回答{i}")

    captured: list = []
    transport = _sequential_transport(_outline_json(answer="答案"), captured_bodies=captured)
    _ask(db, thread, "what about baicalin", transport=transport, history_turns=2)

    sent_messages = captured[0]["messages"][1:]
    history_part = sent_messages[:-1]  # 最后一条是这次 outline 请求
    assert len(history_part) == 4  # 2 轮 = 4 条（2 user + 2 assistant）
    assert history_part[0]["content"] == "问题3"
    assert history_part[-1]["content"] == "回答4"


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


@pytest.mark.parametrize("question", ["Do you have fulltext?", "有全文吗"])
def test_availability_question_without_full_text_says_no(db, thread, question):
    result = _ask(
        db, thread, question, transport=_boom_transport(), has_full_text=False, work_context="标题：T"
    )

    assert result.content.startswith(("No.", "没有。"))


@pytest.mark.parametrize(
    "question",
    [
        "Does the full text mention apoptosis?", "Do you have the full text? Summarize the methods.",
        "全文有没有提到凋亡", "总结一下全文", "看全文", "How about right now",
        "Can you read the full text and summarize it?",
    ],
)
def test_content_questions_are_not_mistaken_for_availability_questions(db, thread, question):
    transport = _sequential_transport(_outline_json(answer="模型答的"))

    assert _ask(db, thread, question, transport=transport).content == "模型答的"


def test_the_outline_call_is_told_the_full_text_is_indexed(db, sectioned_thread):
    captured: list = []
    transport = _sequential_transport(_outline_json(answer="答"), captured_bodies=captured)

    _ask(db, sectioned_thread, "what statistical analysis did they use", transport=transport)

    system = captured[0]["messages"][0]["content"]
    assert "全文已经" in system
    assert "3 个文本块" in system and "覆盖 3 页" in system and "methods" in system


@pytest.mark.parametrize(
    "old_answer",
    [
        "根据标题和摘要来看，讲的是认知韧性。",
        "目前提供的材料里仍然没有全文。",
        "No. I only have the bibliographic metadata, abstract, and section list.",
        "Confirmed: no full text is available in the provided material.",
    ],
)
def test_earlier_no_full_text_replies_are_marked_outdated_for_the_model_only(db, thread, old_answer):
    append_message(db, thread.id, role="user", content="第一问")
    append_message(db, thread.id, role="assistant", content=old_answer)
    captured: list = []
    transport = _sequential_transport(_outline_json(search_keywords=["baicalin"]), _answer_json("答案"), captured_bodies=captured)

    _ask(db, thread, "confirm again", transport=transport)

    for body in captured:
        assert "已经过时" in body["messages"][-1]["content"]
    stored = [m.content for m in list_messages(db, thread.id)]
    assert stored == ["第一问", old_answer, "confirm again", "答案"]


def test_no_outdated_note_when_history_never_denied_full_text(db, thread):
    append_message(db, thread.id, role="user", content="第一问")
    append_message(db, thread.id, role="assistant", content="用了配对 t 检验（见第2页）。")
    captured: list = []
    transport = _sequential_transport(_outline_json(answer="答"), captured_bodies=captured)

    _ask(db, thread, "再说说", transport=transport)

    assert "已经过时" not in captured[0]["messages"][-1]["content"]
