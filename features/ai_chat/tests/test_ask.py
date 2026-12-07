import json

import httpx
import pytest

from domain.chat_threads import append_message, list_messages
from domain.pdf_chunks import ChunkInput, index_work
from features.ai_chat import NO_CONTEXT_MESSAGE, ask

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


def _ask(db, thread, question, *, transport, **kwargs):
    return ask(
        db, thread, question,
        provider="openai_compat", model="gpt-4o-mini", api_key=API_KEY,
        transport=transport, resolve=_FAKE_RESOLVE, **kwargs,
    )


# ── 有全文索引：整篇发给模型，不检索、不截断 ────────────────────────────────


def test_full_text_is_sent_to_the_model(db, thread):
    captured: dict = {}
    result = _ask(
        db, thread, "what does baicalin do",
        transport=_answer_transport("baicalin 能降低细胞凋亡（见第3页）。", captured=captured),
    )

    assert result.role == "assistant"
    sent = [m["content"] for m in captured["body"]["messages"][1:]]
    assert any("baicalin reduces apoptosis in cells" in c for c in sent)
    assert result.citations == []


def test_full_text_includes_every_page_not_just_a_sample(db):
    """曾经把整节/全文截断到固定条数，长文章后半段（含小标题、图）会被
    悄悄漏发给模型——这里用 20 个跨页的块验证不会再发生。"""
    from domain.chat_threads import create_thread

    work_id = 999
    chunks = [
        ChunkInput(page=i, char_start=0, char_end=20, hash=f"h{i}", text=f"marker page {i} content")
        for i in range(1, 21)
    ]
    index_work(db, work_id, chunks)
    thread = create_thread(db, work_id=work_id, account_id=1)

    captured: dict = {}
    _ask(db, thread, "总结一下", transport=_answer_transport("答案", captured=captured))

    sent = " ".join(m["content"] for m in captured["body"]["messages"][1:])
    for i in range(1, 21):
        assert f"marker page {i} content" in sent


def test_work_context_is_included_alongside_full_text(db, thread):
    captured: dict = {}
    _ask(
        db, thread, "what does baicalin do",
        transport=_answer_transport("答案", captured=captured),
        work_context="标题：Baicalin review\n年份：2020",
    )

    sent = " ".join(m["content"] for m in captured["body"]["messages"][1:])
    assert "Baicalin review" in sent
    assert "baicalin reduces apoptosis in cells" in sent


def test_hit_appends_both_user_and_assistant_messages(db, thread):
    _ask(db, thread, "what does baicalin do", transport=_answer_transport("答案"))
    messages = list_messages(db, thread.id)
    assert [m.role for m in messages] == ["user", "assistant"]
    assert messages[0].content == "what does baicalin do"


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

    captured: dict = {}
    result = _ask(
        db, thread, "what does baicalin do",
        transport=_answer_transport("答案", captured=captured),
    )

    sent_messages = captured["body"]["messages"][1:]
    assert NO_CONTEXT_MESSAGE not in [m["content"] for m in sent_messages]
    assert {"role": "user", "content": "第一个问题"} in sent_messages
    assert result.role == "assistant"


def test_history_is_truncated_to_recent_turns(db, thread):
    for i in range(5):
        append_message(db, thread.id, role="user", content=f"问题{i}")
        append_message(db, thread.id, role="assistant", content=f"回答{i}")

    captured: dict = {}
    _ask(
        db, thread, "what about baicalin",
        transport=_answer_transport("答案", captured=captured),
        history_turns=2,
    )

    sent_messages = captured["body"]["messages"][1:]
    history_part = sent_messages[:-1]  # 最后一条是这次问题+材料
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
    transport = _answer_transport("模型答的")

    assert _ask(db, thread, question, transport=transport).content == "模型答的"


def test_the_llm_call_is_told_the_full_text_is_indexed(db, sectioned_thread):
    captured: dict = {}
    _ask(
        db, sectioned_thread, "what statistical analysis did they use",
        transport=_answer_transport("答案", captured=captured),
    )

    system = captured["body"]["messages"][0]["content"]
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
    captured: dict = {}

    _ask(db, thread, "confirm again", transport=_answer_transport("答案", captured=captured))

    assert "已经过时" in captured["body"]["messages"][-1]["content"]
    stored = [m.content for m in list_messages(db, thread.id)]
    assert stored == ["第一问", old_answer, "confirm again", "答案"]


def test_no_outdated_note_when_history_never_denied_full_text(db, thread):
    append_message(db, thread.id, role="user", content="第一问")
    append_message(db, thread.id, role="assistant", content="用了配对 t 检验（见第2页）。")
    captured: dict = {}

    _ask(db, thread, "再说说", transport=_answer_transport("答", captured=captured))

    assert "已经过时" not in captured["body"]["messages"][-1]["content"]
