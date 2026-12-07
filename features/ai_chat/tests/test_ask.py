import json

import httpx
import pytest

from domain.chat_threads import append_message, list_messages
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
        raise AssertionError("这条分支（没有全文索引也没有 work_context）不该发任何 LLM 请求")

    return httpx.MockTransport(handler)


def _sequential_transport(*json_bodies: str, captured_bodies: list | None = None):
    """`has_full_text=True` 时每轮问答至少发一次请求（先问 AI 该怎么找
    材料），选中了章节/关键词的话再发第二次（真正回答）——按顺序各自回不同
    的 JSON，用于测这几次请求衔接对不对。多发一次就 `IndexError`，比"静默
    回最后一条"更早暴露"调用次数不对"这类 bug。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if captured_bodies is not None:
            captured_bodies.append(json.loads(request.content))
        content = json_bodies[calls["n"]]
        calls["n"] += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def _outline_reaction_json(
    *, answer: str | None = None, need_sections: list | None = None, search_keywords: list | None = None
) -> str:
    return json.dumps(
        {"answer": answer, "need_sections": need_sections or [], "search_keywords": search_keywords or []}
    )


def _answer_json(text: str) -> str:
    return json.dumps({"answer": text})


def _ask(db, thread, question, *, transport, **kwargs):
    return ask(
        db, thread, question,
        provider="openai_compat", model="gpt-4o-mini", api_key=API_KEY,
        transport=transport, resolve=_FAKE_RESOLVE, **kwargs,
    )


# ── AI 判断"都帮不上忙"：诚实兜底，但判断这一步本身已经调了一次 LLM ─────────


def test_no_hits_returns_honest_message_after_ai_finds_nothing_useful(db, thread):
    """`thread` 这组 fixture 没有 section，问题又是无厘头内容——AI 判断
    `answer`/`need_sections`/`search_keywords` 都留空。只调了一次判断用
    的 LLM，不是"跳过调用"：`_sequential_transport` 只给一条 JSON，真要发
    第二次请求（回答用的那次）会直接 `IndexError`，用这个确保没发生。"""
    transport = _sequential_transport(_outline_reaction_json())

    result = _ask(db, thread, "zebra migration patterns", transport=transport)

    assert result.role == "system"
    assert result.content == NO_HITS_MESSAGE
    assert result.citations == []


def test_no_hits_still_records_the_users_question(db, thread):
    transport = _sequential_transport(_outline_reaction_json())
    _ask(db, thread, "zebra migration patterns", transport=transport)
    messages = list_messages(db, thread.id)
    assert [m.role for m in messages] == ["user", "system"]


# ── 关键词路由命中：调 LLM，citations 来自检索结果不是模型输出 ─────────────


def test_keyword_route_calls_llm_and_stores_citations_from_retrieval(db, thread):
    """AI 自己选关键词（不是用户原话）去检索，命中后正常走"拼材料调模型"。"""
    transport = _sequential_transport(
        _outline_reaction_json(search_keywords=["baicalin"]),
        _answer_json("baicalin 能降低细胞凋亡（见第3页）。"),
    )

    result = _ask(db, thread, "what does baicalin do", transport=transport)

    assert result.role == "assistant"
    assert "baicalin" in result.content
    assert result.citations == [{"page": 3, "snippet": "baicalin reduces apoptosis in cells"}]


def test_keyword_route_appends_both_user_and_assistant_messages(db, thread):
    transport = _sequential_transport(
        _outline_reaction_json(search_keywords=["baicalin"]), _answer_json("答案")
    )
    _ask(db, thread, "what does baicalin do", transport=transport)
    messages = list_messages(db, thread.id)
    assert [m.role for m in messages] == ["user", "assistant"]
    assert messages[0].content == "what does baicalin do"


def test_keyword_route_works_even_without_any_recognized_sections(db, thread):
    """`thread`/`indexed_work` 这组 fixture 故意不带 section——这是修复
    原来那个设计缺口的关键测试：没识别出任何章节的论文，过去只能靠关键词
    检索"自己当裁判"才能工作，现在裁判权交给 AI 之后，AI 依然可以选关键词
    这条路（它不依赖章节结构），不会因为没有章节列表就彻底哑掉。"""
    transport = _sequential_transport(
        _outline_reaction_json(search_keywords=["baicalin", "apoptosis"]),
        _answer_json("答案"),
    )

    result = _ask(db, thread, "what does baicalin do", transport=transport)

    assert result.role == "assistant"
    assert len(result.citations) == 1


def test_outline_sends_a_no_sections_note_when_none_recognized(db, thread):
    captured: list = []
    transport = _sequential_transport(
        _outline_reaction_json(search_keywords=["baicalin"]), _answer_json("答案"), captured_bodies=captured
    )

    _ask(db, thread, "what does baicalin do", transport=transport)

    first_call_user_message = captured[0]["messages"][-1]["content"]
    assert "没有识别出任何章节" in first_call_user_message


# ── AI 判断该怎么找材料：目录直接答 / 要章节 / 要关键词 / 两者都要 ──────────


_NO_SHARED_TOKEN_QUESTION = "what statistical analysis did they use"  # 和三块正文一个词都不重


def test_outline_direct_answer_skips_fetching_any_section(db, sectioned_thread):
    """光看目录结构（章节名字列表）就能答的问题——模型把答案写进 `answer`，
    不用再发第二次请求去抓正文。`_sequential_transport` 只给一条 JSON，
    真要发第二次请求会直接 `IndexError`，用这个确保只调了一次 LLM。"""
    transport = _sequential_transport(
        _outline_reaction_json(answer="这篇识别出三个部分：introduction、methods、results。")
    )

    result = _ask(db, sectioned_thread, "这篇大概分几个部分", transport=transport)

    assert result.role == "assistant"
    assert "introduction" in result.content
    assert result.citations == []


def test_outline_fetches_a_single_requested_section(db, sectioned_thread):
    transport = _sequential_transport(
        _outline_reaction_json(need_sections=["methods"]), _answer_json("用了配对 t 检验（见第2页）。")
    )

    result = _ask(db, sectioned_thread, _NO_SHARED_TOKEN_QUESTION, transport=transport)

    assert result.role == "assistant"
    assert "t 检验" in result.content
    methods_text = "cells were treated with baicalin for twenty four hours"
    assert result.citations == [{"page": 2, "snippet": methods_text[:200]}]


def test_outline_fetches_multiple_requested_sections(db, sectioned_thread):
    """"总结全文"这类需要纵览全篇的问题，模型可以把好几个章节都列进
    `need_sections`——不再需要单独一条正则去猜"这是不是广泛问题"。"""
    transport = _sequential_transport(
        _outline_reaction_json(need_sections=["introduction", "methods", "results"]),
        _answer_json("全文讲的是 baicalin 对细胞凋亡的影响。"),
    )

    result = _ask(db, sectioned_thread, "总结一下这篇文章", transport=transport)

    assert result.role == "assistant"
    assert len(result.citations) == 3


def test_outline_combines_keyword_hits_and_section_chunks_when_both_requested(db, sectioned_thread):
    """AI 可以同时要章节和关键词（比如"方法部分提到的那个具体数值是多少"类
    问题，既要看章节也要精确定位）——两种材料不是二选一，分别取、合并当
    材料，`citations` 是两边拼起来的。"""
    captured: list = []
    transport = _sequential_transport(
        _outline_reaction_json(need_sections=["methods"], search_keywords=["baicalin"]),
        _answer_json("答案"),
        captured_bodies=captured,
    )

    result = _ask(db, sectioned_thread, "方法部分提到的 baicalin 处理时长是多久", transport=transport)

    assert result.role == "assistant"
    assert len(result.citations) == 2  # 1 个关键词命中 + 1 个章节块
    final_call_content = captured[1]["messages"][-1]["content"]
    assert "按 AI 选出的关键词检索到的片段" in final_call_content
    assert "这些章节的原文" in final_call_content


def test_outline_sends_the_section_list_in_the_reaction_call(db, sectioned_thread):
    captured: list = []
    transport = _sequential_transport(
        _outline_reaction_json(need_sections=["methods"]), _answer_json("答案"), captured_bodies=captured
    )

    _ask(db, sectioned_thread, _NO_SHARED_TOKEN_QUESTION, transport=transport)

    first_call_user_message = captured[0]["messages"][-1]["content"]
    assert "introduction" in first_call_user_message
    assert "methods" in first_call_user_message
    assert "results" in first_call_user_message
    assert _NO_SHARED_TOKEN_QUESTION in first_call_user_message


def test_outline_returns_honest_message_when_model_finds_nothing_useful(db, sectioned_thread):
    """`answer`/`need_sections`/`search_keywords` 都空——模型自己判断章节
    列表和关键词都帮不上忙。不该再往下调回答用的那次 LLM：
    `_sequential_transport` 的 `json_bodies` 只给了一条，真发第二次请求会
    `IndexError`。"""
    transport = _sequential_transport(_outline_reaction_json())

    result = _ask(db, sectioned_thread, _NO_SHARED_TOKEN_QUESTION, transport=transport)

    assert result.role == "system"
    assert result.content == NO_HITS_MESSAGE


def test_outline_treats_a_hallucinated_section_name_as_not_requested(db, sectioned_thread):
    """模型回了一个列表里根本没有的名字——不信它，当没选出来处理，不是
    拿一个编出来的名字去查（那样会查出 0 个块，效果一样，但原因不一样，
    这条测的是"核对过名字"这件事本身）。"""
    transport = _sequential_transport(_outline_reaction_json(need_sections=["statistics"]))

    result = _ask(db, sectioned_thread, _NO_SHARED_TOKEN_QUESTION, transport=transport)

    assert result.role == "system"
    assert result.content == NO_HITS_MESSAGE


def test_outline_reaction_failure_is_not_fatal(db, sectioned_thread):
    """问模型"该怎么找材料"这一步本身的请求失败（鉴权/网络/随便什么）——
    不该让整轮问答报错，只是"这条路也没走通"，落回诚实兜底。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid api key"})

    result = _ask(db, sectioned_thread, _NO_SHARED_TOKEN_QUESTION, transport=httpx.MockTransport(handler))

    assert result.role == "system"
    assert result.content == NO_HITS_MESSAGE


# ── 元信息：标题/作者/期刊/年份/摘要，不管有没有全文索引都会用 ────────────


def test_work_context_is_included_in_the_outline_reaction_call(db, thread):
    """`thread`/`indexed_work` 没有章节——这组同时验证元信息在"没有章节"
    这种情况下也会被带上，不依赖章节结构。"""
    captured: list = []
    transport = _sequential_transport(
        _outline_reaction_json(search_keywords=["baicalin"]), _answer_json("答案"), captured_bodies=captured
    )

    _ask(
        db, thread, "what does baicalin do", transport=transport,
        work_context="标题：Baicalin review\n作者：Zhang, Li\n期刊/出处：J Neurochem\n年份：2020",
    )

    first_call_user_message = captured[0]["messages"][-1]["content"]
    assert "Baicalin review" in first_call_user_message
    assert "Zhang, Li" in first_call_user_message


def test_outline_can_answer_directly_from_work_context_metadata(db, thread):
    """"这篇论文哪年发表的"这类元信息问题——AI 光看 `work_context` 就能答，
    不用再发第二次请求去抓正文或检索。"""
    transport = _sequential_transport(_outline_reaction_json(answer="这篇发表于 2020 年。"))

    result = _ask(
        db, thread, "这篇论文哪年发表的", transport=transport,
        work_context="标题：Baicalin review\n年份：2020",
    )

    assert result.role == "assistant"
    assert "2020" in result.content
    assert result.citations == []


def test_work_context_is_prepended_to_the_final_answer_material(db, thread):
    """有章节/关键词材料时，元信息不是被材料"挤掉"——两者一起发给回答用
    的模型，`citations` 仍然只来自检索/章节块，元信息本身没有页码。"""
    captured: list = []
    transport = _sequential_transport(
        _outline_reaction_json(search_keywords=["baicalin"]), _answer_json("答案"), captured_bodies=captured
    )

    result = _ask(
        db, thread, "what does baicalin do", transport=transport,
        work_context="标题：Baicalin review\n年份：2020",
    )

    final_call_content = captured[1]["messages"][-1]["content"]
    assert "这篇文献的元信息" in final_call_content
    assert "Baicalin review" in final_call_content
    assert result.citations == [{"page": 3, "snippet": "baicalin reduces apoptosis in cells"}]


# ── 没有全文索引：退回标题/摘要，不检索、没有页码 ─────────────────────────


def test_no_full_text_uses_work_context_instead_of_retrieval(db, thread):
    captured: dict = {}
    result = _ask(
        db, thread, "这篇大概讲了什么",
        transport=_answer_transport("讲的是 baicalin 的作用", captured=captured),
        has_full_text=False, work_context="标题：Baicalin study\n摘要：关于黄芩素的综述",
    )

    assert result.role == "assistant"
    assert result.citations == []  # 没有检索，没有页码来源
    sent_messages = captured["body"]["messages"][1:]
    assert any("Baicalin study" in m["content"] for m in sent_messages)


def test_no_full_text_and_no_work_context_is_an_honest_system_message(db, thread):
    result = _ask(
        db, thread, "随便问点什么",
        transport=_boom_transport(), has_full_text=False, work_context=None,
    )

    assert result.role == "system"
    assert result.content == NO_CONTEXT_MESSAGE


def test_no_full_text_does_not_touch_the_fts_index_even_if_question_would_match(db, thread):
    """即使这篇其实有索引过的 chunk（`thread` 这个 fixture 本身就是），
    `has_full_text=False` 也不该去检索/问 AI 该怎么找材料——那个标记是
    调用方（app 层）说"这篇没有主 PDF"，不是"搜不搜得到"的事后判断。"""
    captured: dict = {}
    _ask(
        db, thread, "what does baicalin do",
        transport=_answer_transport("答案", captured=captured),
        has_full_text=False, work_context="标题：占位",
    )
    sent_messages = captured["body"]["messages"][1:]
    assert not any("章节" in m["content"] or "关键词" in m["content"] for m in sent_messages)


# ── 多轮历史：截断 + 过滤 system 消息 ──────────────────────────────────────


def test_history_excludes_system_messages(db, thread):
    append_message(db, thread.id, role="user", content="第一个问题")
    append_message(db, thread.id, role="system", content=NO_HITS_MESSAGE)

    captured: dict = {}
    # `{"answer": "答案"}` 当响应，被解析成 `_OutlineReaction(answer="答案")`
    # 时就是"目录直接答"——只发一次请求，但这次请求本身也带着完整
    # history，用来验证 history 过滤/截断足够了，不需要第二次请求。
    result = _ask(
        db, thread, "what does baicalin do",
        transport=_answer_transport("答案", captured=captured),
    )

    sent_messages = captured["body"]["messages"][1:]  # [0] 是适配器自己拼的 system
    assert NO_HITS_MESSAGE not in [m["content"] for m in sent_messages]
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
    transport = _sequential_transport(_outline_reaction_json(answer="模型答的"))

    assert _ask(db, thread, question, transport=transport).content == "模型答的"


def test_both_llm_calls_are_told_the_full_text_is_indexed(db, sectioned_thread):
    captured: list = []
    transport = _sequential_transport(
        _outline_reaction_json(need_sections=["methods"]), _answer_json("答案"), captured_bodies=captured
    )

    _ask(db, sectioned_thread, _NO_SHARED_TOKEN_QUESTION, transport=transport)

    for body in captured:
        system = body["messages"][0]["content"]
        assert "全文已经索引好" in system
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
    transport = _sequential_transport(
        _outline_reaction_json(search_keywords=["baicalin"]), _answer_json("答案"), captured_bodies=captured
    )

    _ask(db, thread, "confirm again", transport=transport)

    for body in captured:
        assert "已经过时" in body["messages"][-1]["content"]
    stored = [m.content for m in list_messages(db, thread.id)]
    assert stored == ["第一问", old_answer, "confirm again", "答案"]


def test_no_outdated_note_when_history_never_denied_full_text(db, thread):
    append_message(db, thread.id, role="user", content="第一问")
    append_message(db, thread.id, role="assistant", content="用了配对 t 检验（见第2页）。")
    captured: list = []
    transport = _sequential_transport(_outline_reaction_json(answer="答"), captured_bodies=captured)

    _ask(db, thread, "再说说", transport=transport)

    assert "已经过时" not in captured[0]["messages"][-1]["content"]
