import json

import httpx
import pytest

from domain.intents import list_intent_versions
from features.query_planner import (
    RelevanceJudgeFailed,
    compile_intent_query,
    judge_relevance,
)

_FAKE_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731


def _openai_transport(query: str, rationale: str = "因为这是核心关键词"):
    content = json.dumps({"query": query, "rationale": rationale})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def _error_transport(status_code: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": "nope"})

    return httpx.MockTransport(handler)


def test_compile_via_openai_compat_creates_ready_version(db, intent_id):
    transport = _openai_transport("CRISPR base editing in vivo delivery")

    version = compile_intent_query(
        db, intent_id=intent_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert version.status == "ready"
    assert version.source == "ai"
    assert version.model == "gpt-4o-mini"
    assert version.query_json == {
        "query": "CRISPR base editing in vivo delivery",
        "rationale": "因为这是核心关键词",
    }


def test_compile_llm_error_creates_failed_version_not_raises(db, intent_id):
    transport = _error_transport(500)

    version = compile_intent_query(
        db, intent_id=intent_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert version.status == "failed"
    assert version.source == "ai"
    assert version.error
    assert version.query_json == {}


def test_compile_failed_version_does_not_shadow_previous_ready_version(db, intent_id):
    ok_transport = _openai_transport("good query")
    compile_intent_query(
        db, intent_id=intent_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=ok_transport, resolve=_FAKE_RESOLVE,
    )

    from domain.intents import get_latest_ready_version

    bad_transport = _error_transport(500)
    compile_intent_query(
        db, intent_id=intent_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=bad_transport, resolve=_FAKE_RESOLVE,
    )

    latest_ready = get_latest_ready_version(db, intent_id)
    assert latest_ready is not None
    assert latest_ready.query_json["query"] == "good query"
    assert len(list_intent_versions(db, intent_id)) == 2


# ── judge_relevance ───────────────────────────────────────────────────────


def _relevance_transport(relevant: bool, reason: str = "摘要里提到了关注点的核心术语"):
    content = json.dumps({"relevant": relevant, "reason": reason})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def test_judge_relevance_true(db, intent_id):
    transport = _relevance_transport(True, "标题直接提到了 CRISPR 体内递送")

    result = judge_relevance(
        db, intent_id=intent_id, candidate_title="A new in vivo CRISPR delivery system",
        candidate_abstract="...", provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert result.relevant is True
    assert "CRISPR" in result.reason


def test_judge_relevance_llm_error_raises_not_swallowed(db, intent_id):
    transport = _error_transport(500)

    with pytest.raises(RelevanceJudgeFailed):
        judge_relevance(
            db, intent_id=intent_id, candidate_title="x", candidate_abstract="y",
            provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
            transport=transport, resolve=_FAKE_RESOLVE,
        )
