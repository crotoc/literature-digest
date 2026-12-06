import json

import httpx
import pytest

from caps.bibformats import Person
from domain.ai_tag_templates import create_template as create_tag_template
from domain.ai_tag_templates import list_templates as list_tag_templates
from domain.tags import create_tag, list_tags_for_work, set_tag_enabled
from domain.usage import get_usage
from domain.works import create_work, list_provenance, update_work
from features.ai_enrichment import (
    MAX_NEW_TAGS_PER_CALL,
    NO_SELECTED_TAG_TEMPLATE_ERROR,
    NO_TAG_TEMPLATE_ERROR,
    AiEnrichmentError,
    create_ai_profile,
    review_work,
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


def _capture_transport(payload: dict, seen: dict):
    content = json.dumps(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        seen["sent"] = json.loads(request.content.decode())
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


def test_tag_work_refuses_when_every_template_is_unselected(db, library_id):
    work = create_work(db, library_id=library_id, title="T")
    _tag_template(db, "有但没选", enabled=False)
    profile = _profile(db)

    with pytest.raises(AiEnrichmentError) as exc:
        _tag(db, library_id, work.id, profile, _openai_transport({"tags": []}))

    assert str(exc.value) == NO_SELECTED_TAG_TEMPLATE_ERROR


def test_only_the_selected_templates_angles_reach_the_prompt(db, library_id):
    work = create_work(db, library_id=library_id, title="T")
    _tag_template(db, "要的", instruction="按研究方法打标签")
    _tag_template(db, "不要的", instruction="按不存在的角度打标签", enabled=False)
    profile = _profile(db)
    seen: dict = {}

    _tag(db, library_id, work.id, profile, _capture_transport({"tags": ["x"]}, seen))

    prompt = "\n".join(m["content"] for m in seen["sent"]["messages"])
    assert "按研究方法打标签" in prompt
    assert "按不存在的角度打标签" not in prompt


def test_tag_work_and_review_work_coexist_without_duplicate_errors(db, library_id):
    """两条路径并存（用户 2026-11-10 确认保持现状）：都写 `origin="ai"`，
    `add_tag_to_work` 本身幂等，不会因为两条路都跑过而出错或重复记录。"""
    from domain.ai_reviews import create_template as create_review_template

    work = create_work(db, library_id=library_id, title="T")
    create_review_template(db, account_id=ACCOUNT, name="点评模板", instruction="写点什么")
    _tag_template(db, "标签模板")
    profile = _profile(db)

    review_work(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work.id, connection_id=profile.id,
        period="2026-11", resolve=_FAKE_RESOLVE,
        transport=_openai_transport({"sections": [{"key": "ignored", "body": "x"}], "tags": ["shared-tag"]}),
    )
    _tag(db, library_id, work.id, profile, _openai_transport({"tags": ["shared-tag"]}))

    names = {t.name for t in list_tags_for_work(db, work.id)}
    assert names == {"shared-tag"}


# ── 库里已有的标签要发进提示词（2026-11-11）──────────────────────────────────
#
# 之前只在模型回答之后靠 `_align_tags` 按拼写对齐，模型压根不知道库里已经
# 有哪些标签——同一个意思换个新说法对齐救不了。现在把标签池发在生成之前。


def test_existing_enabled_tags_reach_the_prompt(db, library_id):
    work = create_work(db, library_id=library_id, title="T")
    create_tag(db, library_id=library_id, name="single-cell")
    create_tag(db, library_id=library_id, name="rna-seq")
    _tag_template(db, "主题")
    profile = _profile(db)
    seen: dict = {}

    _tag(db, library_id, work.id, profile, _capture_transport({"tags": ["x"]}, seen))

    prompt = "\n".join(m["content"] for m in seen["sent"]["messages"])
    assert "single-cell" in prompt
    assert "rna-seq" in prompt
    assert "库里已经在用的标签" in prompt


def test_disabled_tags_do_not_reach_the_prompt(db, library_id):
    """停用就是用户说过"别用它"，不该被打标签这条路又建议回来——理由同
    `_align_tags` 对齐那一步。"""
    work = create_work(db, library_id=library_id, title="T")
    disabled = create_tag(db, library_id=library_id, name="retracted-method")
    set_tag_enabled(db, disabled.id, enabled=False)
    _tag_template(db, "主题")
    profile = _profile(db)
    seen: dict = {}

    _tag(db, library_id, work.id, profile, _capture_transport({"tags": ["x"]}, seen))

    prompt = "\n".join(m["content"] for m in seen["sent"]["messages"])
    assert "retracted-method" not in prompt


def test_an_empty_tag_pool_adds_no_dangling_instruction(db, library_id):
    """一个标签都没有时不该出现"优先从下面列表里选"这句话——那时根本没有
    列表，照抄理由同 `features/tag_grouping._existing_groups_block`。"""
    work = create_work(db, library_id=library_id, title="T")
    _tag_template(db, "主题")
    profile = _profile(db)
    seen: dict = {}

    _tag(db, library_id, work.id, profile, _capture_transport({"tags": ["x"]}, seen))

    prompt = "\n".join(m["content"] for m in seen["sent"]["messages"])
    assert "库里已经在用的标签" not in prompt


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


def test_the_prompt_states_the_new_tag_cap(db, library_id):
    work = create_work(db, library_id=library_id, title="T")
    _tag_template(db, "主题")
    profile = _profile(db)
    seen: dict = {}

    _tag(db, library_id, work.id, profile, _capture_transport({"tags": ["x"]}, seen))

    prompt = "\n".join(m["content"] for m in seen["sent"]["messages"])
    assert f"最多 {MAX_NEW_TAGS_PER_CALL} 个" in prompt


def test_only_the_most_used_existing_tags_reach_the_prompt(db, library_id):
    """提示词里的「库里已有的标签」只列最常用的前 30 个——标签多的库全列的话
    这段提示词随标签数线性变长，而且让模型自己从几百个里挑，效果反而更差。

    ★ 名字刻意反着排字母序（最常用的那个叫 `zzz-popular`，冷门的都叫
    `aaa-rare-*`）：这样"它进了前 30"只能是因为挂文献数排序生效，不会被
    "恰好字母序也靠前"这个巧合掩盖住。
    """
    from domain.tags import add_tag_to_work

    popular = create_tag(db, library_id=library_id, name="zzz-popular")
    for i in range(5):
        host = create_work(db, library_id=library_id, title=f"popular host {i}")
        add_tag_to_work(db, library_id=library_id, work_id=host.id, tag_id=popular.id)
    for i in range(32):
        rare = create_tag(db, library_id=library_id, name=f"aaa-rare-{i:02d}")
        rare_work = create_work(db, library_id=library_id, title=f"rare host {i}")
        add_tag_to_work(db, library_id=library_id, work_id=rare_work.id, tag_id=rare.id)

    work = create_work(db, library_id=library_id, title="T")
    _tag_template(db, "主题")
    profile = _profile(db)
    seen: dict = {}

    _tag(db, library_id, work.id, profile, _capture_transport({"tags": ["x"]}, seen))

    prompt = "\n".join(m["content"] for m in seen["sent"]["messages"])
    assert "zzz-popular" in prompt
    # 挂文献数一样（都是 1）的 32 个冷门标签里，按名字排序垫底的那几个挤不进
    # 剩下的 29 个名额（1 个名额给了 zzz-popular）。
    assert "aaa-rare-29" not in prompt
    assert "aaa-rare-30" not in prompt
    assert "aaa-rare-31" not in prompt
    assert "aaa-rare-00" in prompt
