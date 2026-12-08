import json

import httpx

from domain.tags import create_tag
from features.tag_grouping import (
    MIN_POOL_FOR_GROUPING,
    propose_ai_simplify,
)

_FAKE_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731


def _pad_pool(db, library_id, *, extra=MIN_POOL_FOR_GROUPING):
    """同 `test_ai_proposals.py` 的 `_pad_pool`——把标签池垫到地板以上，
    不然 `propose_ai_simplify` 在联网之前就返回空提案。"""
    return [create_tag(db, library_id=library_id, name=f"pad-{i}") for i in range(extra)]


def _transport(merges: list[dict], disables: list[dict]):
    content = json.dumps({"merges": merges, "disables": disables})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def test_propose_ai_simplify_returns_valid_merges_and_disables(db, library_id):
    _pad_pool(db, library_id)
    a = create_tag(db, library_id=library_id, name="iranian-patients")
    b = create_tag(db, library_id=library_id, name="patient-population")
    c = create_tag(db, library_id=library_id, name="screening")

    transport = _transport(
        merges=[{"name": "patient-population", "tag_ids": [a.id, b.id]}],
        disables=[{"tag_id": c.id, "reason": "太泛"}],
    )

    proposal = propose_ai_simplify(
        db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert len(proposal.merges) == 1
    assert proposal.merges[0].name == "patient-population"
    assert set(proposal.merges[0].tag_ids) == {a.id, b.id}
    assert len(proposal.disables) == 1
    assert proposal.disables[0].tag_id == c.id
    assert proposal.disables[0].reason == "太泛"


def test_a_tag_claimed_by_a_merge_is_dropped_from_disables(db, library_id):
    """同一个标签不能既建议合并又建议停用——合并已经处理了它，停用那条是
    冗余建议，直接丢掉，不是报错（模型偶尔会在两边都提一下同一个 id）。"""
    _pad_pool(db, library_id)
    a = create_tag(db, library_id=library_id, name="iranian-patients")
    b = create_tag(db, library_id=library_id, name="patient-population")

    transport = _transport(
        merges=[{"name": "patient-population", "tag_ids": [a.id, b.id]}],
        disables=[{"tag_id": a.id, "reason": "也太细"}],
    )

    proposal = propose_ai_simplify(
        db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert len(proposal.merges) == 1
    assert proposal.disables == ()
