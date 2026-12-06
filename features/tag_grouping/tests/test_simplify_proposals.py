import json

import httpx

from domain.tags import create_tag
from features.tag_grouping import (
    MAX_SIMPLIFY_MERGE_SIZE,
    MIN_POOL_FOR_GROUPING,
    TagGroupingError,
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


def _error_transport(status_code: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": "nope"})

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


def test_duplicate_disable_entries_for_the_same_tag_are_collapsed(db, library_id):
    _pad_pool(db, library_id)
    a = create_tag(db, library_id=library_id, name="screening")

    transport = _transport(
        merges=[],
        disables=[
            {"tag_id": a.id, "reason": "太泛"},
            {"tag_id": a.id, "reason": "又说一遍"},
        ],
    )

    proposal = propose_ai_simplify(
        db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert len(proposal.disables) == 1


def test_a_disable_for_an_unknown_tag_id_is_dropped(db, library_id):
    _pad_pool(db, library_id)

    transport = _transport(merges=[], disables=[{"tag_id": 999_999, "reason": "不存在"}])

    proposal = propose_ai_simplify(
        db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert proposal.disables == ()


def test_a_merge_cluster_with_an_unknown_tag_id_only_keeps_the_known_ones(db, library_id):
    _pad_pool(db, library_id)
    a = create_tag(db, library_id=library_id, name="iranian-patients")
    b = create_tag(db, library_id=library_id, name="patient-population")

    transport = _transport(
        merges=[{"name": "patient-population", "tag_ids": [a.id, b.id, 999_999]}],
        disables=[],
    )

    proposal = propose_ai_simplify(
        db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert set(proposal.merges[0].tag_ids) == {a.id, b.id}


def test_a_merge_cluster_over_the_simplify_size_limit_is_dropped(db, library_id):
    _pad_pool(db, library_id)
    tags = [create_tag(db, library_id=library_id, name=f"specific-{i}") for i in range(MAX_SIMPLIFY_MERGE_SIZE + 1)]

    transport = _transport(
        merges=[{"name": "umbrella", "tag_ids": [t.id for t in tags]}],
        disables=[],
    )

    proposal = propose_ai_simplify(
        db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert proposal.merges == ()


def test_a_single_tag_merge_cluster_is_dropped(db, library_id):
    """合并至少要两个标签——「并进一个已有的概括标签」本来就该把那个已有
    标签的 id 也列进 `tag_ids`，光一个 id 没法合并（`merge_tags` 的硬要求）。"""
    _pad_pool(db, library_id)
    a = create_tag(db, library_id=library_id, name="iranian-patients")

    transport = _transport(merges=[{"name": "patient-population", "tag_ids": [a.id]}], disables=[])

    proposal = propose_ai_simplify(
        db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert proposal.merges == ()


def test_a_pool_too_small_to_simplify_never_reaches_the_model(db, library_id):
    create_tag(db, library_id=library_id, name="only-one")

    proposal = propose_ai_simplify(
        db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(AssertionError("不该发请求"))),
        resolve=_FAKE_RESOLVE,
    )

    assert proposal.merges == ()
    assert proposal.disables == ()


def test_propose_ai_simplify_raises_tag_grouping_error_on_llm_failure(db, library_id):
    _pad_pool(db, library_id)

    try:
        propose_ai_simplify(
            db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
            transport=_error_transport(500), resolve=_FAKE_RESOLVE,
        )
    except TagGroupingError:
        return
    raise AssertionError("应该抛 TagGroupingError")


def test_propose_ai_simplify_rejects_unsupported_provider(db, library_id):
    _pad_pool(db, library_id)

    try:
        propose_ai_simplify(
            db, library_id=library_id, provider="nope", model="gpt-4o-mini", api_key="sk-test",
        )
    except TagGroupingError:
        return
    raise AssertionError("应该抛 TagGroupingError")
