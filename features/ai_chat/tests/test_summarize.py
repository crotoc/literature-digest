import json

import httpx
import pytest

from domain.chat_threads import append_message
from features.ai_chat import AiChatError, summarize_thread

API_KEY = "sk-test"
_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731


def _transport(payload: dict, *, calls: list | None = None):
    content = json.dumps(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def _summarize(db, thread, transport):
    return summarize_thread(
        db, thread, provider="openai_compat", model="m", api_key=API_KEY,
        base_url="https://llm.example/v1", transport=transport, resolve=_RESOLVE,
    )


def test_empty_thread_does_not_call_llm(db, thread):
    calls: list = []
    out = _summarize(db, thread, _transport({"summary": "x", "tags": []}, calls=calls))
    assert out.summary == "没有实质讨论" and out.tags == []
    assert calls == []


def test_summary_and_tags_from_transcript(db, thread):
    append_message(db, thread.id, role="user", content="baicalin 怎么减少凋亡？")
    append_message(db, thread.id, role="assistant", content="通过抑制 caspase-3。")
    append_message(db, thread.id, role="system", content="一条系统提示，不该进转写")
    calls: list = []
    out = _summarize(db, thread, _transport(
        {"summary": "讨论了 baicalin 抗凋亡机制", "tags": ["apoptosis", " ", "baicalin"]}, calls=calls,
    ))
    assert out.summary == "讨论了 baicalin 抗凋亡机制"
    assert out.tags == ["apoptosis", "baicalin"]
    sent = calls[0]["messages"][-1]["content"]
    assert "baicalin 怎么减少凋亡" in sent and "caspase-3" in sent and "系统提示" not in sent


def test_llm_failure_is_ai_chat_error(db, thread):
    append_message(db, thread.id, role="user", content="q")
    bad = httpx.MockTransport(lambda r: httpx.Response(500, json={"error": "x"}))
    with pytest.raises(AiChatError):
        _summarize(db, thread, bad)
