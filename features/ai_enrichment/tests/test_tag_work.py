import json

import httpx
import pytest

from caps.bibformats import Person
from domain.ai_tag_templates import create_template as create_tag_template
from domain.ai_tag_templates import list_templates as list_tag_templates
from domain.tags import create_tag, list_tags_for_work
from domain.usage import get_usage
from domain.works import create_work, list_provenance, update_work
from features.ai_enrichment import (
    MAX_NEW_TAGS_PER_CALL,
    NO_TAG_TEMPLATE_ERROR,
    AiEnrichmentError,
    create_ai_profile,
    tag_work,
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


def _tag_template(db, name, instruction="按主题打标签", **kwargs):
    return create_tag_template(db, account_id=ACCOUNT, name=name, instruction=instruction, **kwargs)


def _tag(db, library_id, work_id, profile, transport, **kwargs):
    return tag_work(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_id,
        connection_id=profile.id, period="2026-11", transport=transport,
        resolve=_FAKE_RESOLVE, **kwargs,
    )


def test_tag_work_writes_tags_and_records_provenance(db, library_id):
    work = create_work(db, library_id=library_id, title="Deep learning for neuro-oncology")
    update_work(db, work.id, authors=[Person(given="A", family="Smith")], year=2024)
    _tag_template(db, "主题")
    profile = _profile(db)

    result = _tag(
        db, library_id, work.id, profile, _openai_transport({"tags": ["deep-learning", "oncology"]})
    )

    assert set(result.tags) == {"deep-learning", "oncology"}
    assert {t.name for t in list_tags_for_work(db, work.id)} == {"deep-learning", "oncology"}

    provenance = list_provenance(db, work.id)
    assert len(provenance) == 1
    assert provenance[0].source == "ai_tag"
    assert set(provenance[0].payload["tags"]) == {"deep-learning", "oncology"}

    assert get_usage(db, account_id=ACCOUNT, period="2026-11", kind="ai_enrichment") == 1


def test_tag_work_without_any_template_says_what_to_do_and_writes_nothing(db, library_id):
    work = create_work(db, library_id=library_id, title="T")
    profile = _profile(db)
    assert list_tag_templates(db, account_id=ACCOUNT) == []

    with pytest.raises(AiEnrichmentError) as exc:
        _tag(db, library_id, work.id, profile, _error_transport(500))

    assert str(exc.value) == NO_TAG_TEMPLATE_ERROR
    assert "设置页" in str(exc.value) and "AI 标签模板" in str(exc.value)
    assert list_tags_for_work(db, work.id) == []


# ── 新标签上限（2026-11-30）───────────────────────────────────────────────
#
# 库里已有标签的提示词只是请求，不是强制——真实账号撞到过 74% 的标签只挂过
# 1 篇文献，就是软提示没拦住的结果。这里补一道硬闸：复用已有标签不限数量，
# 但真正新造的最多 `MAX_NEW_TAGS_PER_CALL` 个，超额按模型给的顺序丢弃。


def test_new_tags_beyond_the_cap_are_dropped_but_reused_ones_are_not(db, library_id):
    work = create_work(db, library_id=library_id, title="T")
    create_tag(db, library_id=library_id, name="reused")
    _tag_template(db, "主题")
    profile = _profile(db)
    new_names = [f"brand-new-{i}" for i in range(MAX_NEW_TAGS_PER_CALL + 2)]

    result = _tag(
        db, library_id, work.id, profile,
        _openai_transport({"tags": ["reused", *new_names]}),
    )

    assert "reused" in result.tags
    kept_new = [name for name in result.tags if name != "reused"]
    assert kept_new == new_names[:MAX_NEW_TAGS_PER_CALL]
    for dropped in new_names[MAX_NEW_TAGS_PER_CALL:]:
        assert dropped not in result.tags
