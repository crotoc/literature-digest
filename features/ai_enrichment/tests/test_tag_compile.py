import json

import httpx

from domain.ai_tag_templates import list_templates
from features.ai_enrichment import (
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


def _profile(db):
    return create_ai_profile(
        db, account_id=ACCOUNT, provider="openai_compat", name="p", model="gpt-4o-mini", api_key=API_KEY
    )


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
