import json

import httpx
import pytest

from domain.ai_tag_templates import list_templates
from features.ai_enrichment import (
    MAX_INSTRUCTION_CHARS,
    AiEnrichmentError,
    compile_tag_template,
    create_ai_profile,
)

ACCOUNT = 1
API_KEY = "sk-test"
_FAKE_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731


def _openai_transport(payload: dict):
    content = json.dumps(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def _error_transport(status_code: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": "nope"})

    return httpx.MockTransport(handler)


def _profile(db):
    return create_ai_profile(
        db, account_id=ACCOUNT, provider="openai_compat", name="p", model="gpt-4o-mini", api_key=API_KEY
    )


def test_compiling_a_description_gives_back_an_instruction(db):
    profile = _profile(db)

    compiled = compile_tag_template(
        db,
        connection_id=profile.id,
        name="研究方法",
        description="我想按研究方法打标签",
        transport=_openai_transport({"instruction": "按研究方法挑 1-2 个标签……"}),
        resolve=_FAKE_RESOLVE,
    )

    assert compiled.instruction == "按研究方法挑 1-2 个标签……"
    assert compiled.name == "研究方法"
    assert compiled.model == "gpt-4o-mini"


def test_compiling_writes_nothing_to_the_database(db):
    """★ 编译结果是提案，不落库——和点评模板、两个标签分组提案按钮同一个产品
    选择。"""
    profile = _profile(db)

    compile_tag_template(
        db,
        connection_id=profile.id,
        name="随便",
        description="随便写点什么",
        transport=_openai_transport({"instruction": "要求"}),
        resolve=_FAKE_RESOLVE,
    )

    assert list_templates(db, account_id=ACCOUNT) == []


def test_compiling_without_a_description_is_refused_before_any_llm_call(db):
    profile = _profile(db)

    with pytest.raises(AiEnrichmentError):
        compile_tag_template(
            db,
            connection_id=profile.id,
            name="x",
            description="   ",
            transport=_error_transport(500),
            resolve=_FAKE_RESOLVE,
        )


def test_an_overlong_compiled_instruction_gets_truncated(db):
    profile = _profile(db)

    compiled = compile_tag_template(
        db,
        connection_id=profile.id,
        name="啰嗦",
        description="写一个很长的要求",
        transport=_openai_transport({"instruction": "啊" * 5000}),
        resolve=_FAKE_RESOLVE,
    )

    assert len(compiled.instruction) == MAX_INSTRUCTION_CHARS


def test_an_empty_compiled_instruction_is_an_error_not_an_empty_template(db):
    profile = _profile(db)

    with pytest.raises(AiEnrichmentError):
        compile_tag_template(
            db,
            connection_id=profile.id,
            name="x",
            description="写点东西",
            transport=_openai_transport({"instruction": "   "}),
            resolve=_FAKE_RESOLVE,
        )
