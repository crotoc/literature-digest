import json

import httpx
import pytest

from domain.tags import create_tag
from features.tag_grouping import (
    MAX_CLUSTER_SIZE,
    MIN_POOL_FOR_GROUPING,
    TagGroupingError,
    propose_ai_duplicates,
    propose_ai_groups,
)

_FAKE_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731


def _pad_pool(db, library_id, *, extra=MIN_POOL_FOR_GROUPING):
    """把标签池垫到 `MIN_POOL_FOR_GROUPING` 以上，好让 LLM 那一段真的跑到。

    「AI 建议分组」在池子小于这个数时**在联网之前**就返回 `[]`（2026-10-22
    加的地板：8 个标签里 6 个来自同一篇文献时，模型只能硬凑——用户当时的原话
    是"现在的 ai 建议分组非常扯"）。所以凡是要验"模型吐了什么、护栏怎么处理"
    的测试，都得先把池子垫够，否则它们会在地板上就通过/失败，和自己的名字说的
    不是一回事。

    垫出来的标签名字刻意是 `pad-<i>`：互相之间没有任何语义关系，模型该怎么
    分组这件事不会被它们带偏（真实 LLM 的测试另说，这里是 MockTransport）。
    """
    return [create_tag(db, library_id=library_id, name=f"pad-{i}") for i in range(extra)]


def _openai_transport(clusters: list[dict]):
    content = json.dumps({"clusters": clusters})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def _anthropic_transport(clusters: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "content": [
                {"type": "tool_use", "name": "emit_result", "input": {"clusters": clusters}}
            ]
        }
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler)


def _error_transport(status_code: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": "nope"})

    return httpx.MockTransport(handler)


def test_propose_ai_groups_returns_valid_clusters_via_openai_compat(db, library_id):
    _pad_pool(db, library_id)
    a = create_tag(db, library_id=library_id, name="neuro")
    b = create_tag(db, library_id=library_id, name="neuroscience")
    create_tag(db, library_id=library_id, name="cooking")

    transport = _openai_transport([{"name": "神经科学", "tag_ids": [a.id, b.id]}])

    proposals = propose_ai_groups(
        db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert len(proposals) == 1
    # ★ 2026-10-21：组名**原样留着模型挑的那个**，哪怕它不是组里任何一个标签名。
    # 这正是"桶"和"合并"的分界：一个叫「物种」的组装着 mouse/rat/human 是对的，
    # 而把它改写成组里某一个成员名（`_prefer_name` 在合并那条路上做的事）会把
    # 这个功能废掉——组名就该是那个上层名字。
    assert proposals[0].name == "神经科学"
    assert set(proposals[0].tag_ids) == {a.id, b.id}


def test_propose_ai_duplicates_returns_valid_clusters_via_anthropic(db, library_id):
    a = create_tag(db, library_id=library_id, name="ML")
    b = create_tag(db, library_id=library_id, name="ml")

    transport = _anthropic_transport([{"name": "ML", "tag_ids": [a.id, b.id]}])

    proposals = propose_ai_duplicates(
        db, library_id=library_id, provider="anthropic", model="claude-haiku-4-5-20251001",
        api_key="sk-ant-test", transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert len(proposals) == 1
    assert set(proposals[0].tag_ids) == {a.id, b.id}


def test_propose_ai_groups_drops_clusters_with_unknown_tag_ids(db, library_id):
    _pad_pool(db, library_id)
    a = create_tag(db, library_id=library_id, name="neuro")

    transport = _openai_transport([{"name": "幻觉分组", "tag_ids": [a.id, 999999]}])

    proposals = propose_ai_groups(
        db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert proposals == []


def test_propose_ai_groups_raises_tag_grouping_error_on_llm_failure(db, library_id):
    _pad_pool(db, library_id)
    create_tag(db, library_id=library_id, name="a")
    create_tag(db, library_id=library_id, name="b")

    transport = _error_transport(401)

    with pytest.raises(TagGroupingError):
        propose_ai_groups(
            db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="bad-key",
            transport=transport, resolve=_FAKE_RESOLVE,
        )


# ── 不信任模型输出：两条护栏 ─────────────────────────────────────────────
#
# 提示词里写了同样的规则，但提示词只是请求。每一组提案在页面上都是一个
# 「确认合并」按钮，点下去不可逆，所以这两条必须在代码里执行。


def test_a_tag_is_never_claimed_by_two_merge_clusters(db, library_id):
    """★ 两组共用同一个标签时，合并完第一组那个标签就不在了，第二组点下去
    只会报错或者合出用户没预期的结果。所以后出现的那一组要让位。

    ★ 这道护栏**只在合并这条路上**。分组那边（2026-10-22 多对多之后）刻意
    放开了——一个标签本来就可以属于几个组，拦掉它等于把刚要回来的那个能力
    又关掉，见 `test_the_same_tag_may_appear_in_two_proposed_groups`。
    """
    a = create_tag(db, library_id=library_id, name="ML").id
    b = create_tag(db, library_id=library_id, name="machine learning").id
    c = create_tag(db, library_id=library_id, name="机器学习").id

    proposals = propose_ai_duplicates(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        transport=_openai_transport([
            {"name": "ML", "tag_ids": [a, b]},
            {"name": "机器学习", "tag_ids": [b, c]},   # b 已经被上一组用掉了
        ]),
        resolve=_FAKE_RESOLVE,
    )

    claimed = [tid for proposal in proposals for tid in proposal.tag_ids]
    assert len(claimed) == len(set(claimed))
    assert proposals[0].tag_ids == (a, b)
    # 第二组剔掉 b 之后只剩 c 一个，不够两个，整组丢掉
    assert len(proposals) == 1


def test_an_oversized_merge_cluster_is_dropped_as_a_taxonomy(db, library_id):
    """超过 MAX_CLUSTER_SIZE 的一组几乎一定是模型在建分类树（"这些都是疾病"），
    而合并掉就再也分不出哪篇是哪个病。

    ★ 这一条只对**合并**那条路成立（2026-10-21 从 `propose_ai_groups` 挪过来）：
    7 个标签放进同一个**分组**完全正常，分组还可逆。两个上限守的不是同一件事。"""
    ids = [
        create_tag(db, library_id=library_id, name=f"t{i}").id
        for i in range(MAX_CLUSTER_SIZE + 1)
    ]

    proposals = propose_ai_duplicates(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        transport=_openai_transport([{"name": "t0", "tag_ids": ids}]),
        resolve=_FAKE_RESOLVE,
    )

    assert proposals == []


def test_a_pool_too_small_to_group_never_reaches_the_model(db, library_id):
    """★ 标签池不到 `MIN_POOL_FOR_GROUPING` 就**在联网之前**返回空列表。

    2026-10-22 的来历：用户说"现在的 ai 建议分组非常扯"。拿他真实的库查下来，
    池子一共 8 个标签、其中 6 个来自同一篇文献——**压根没有东西可分**，而模型
    被问到了就一定会答，于是硬凑出几个桶。地板治的是这个：没到那个量，分组
    这件事本身还不成立。

    断言"一次请求都没发"而不只是"结果为空"：结果为空有两种来源（没问 / 问了
    但模型说没有），只断言结果的话这道地板哪天没了也看不出来——而那时账单和
    "很扯的提案"会一起回来。
    """
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"clusters": []}'}}]})

    for i in range(MIN_POOL_FOR_GROUPING - 1):
        create_tag(db, library_id=library_id, name=f"t{i}")

    proposals = propose_ai_groups(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        transport=httpx.MockTransport(handler), resolve=_FAKE_RESOLVE,
    )

    assert proposals == []
    assert calls == []


# ── 合并后那个名字用哪种语言（用户 2026-10-20："中英文也要对齐，最好英文"）──


def test_the_merged_name_prefers_the_english_spelling(db, library_id):
    """★ 一组里中英两种写法都有时，合并后留英文那个。提示词里写了同一条，
    这里是执行——每一组都是一次不可逆的合并，不能只靠提示词。

    （2026-10-21 从 `propose_ai_groups` 挪到这条路：合并后活下来的名字**必须**
    是组里某一个真名字，所以这道护栏在这儿有意义；分组那边组名本来就可以是
    上层新名字，改写它只会把功能废掉——见下面那条。）"""
    zh = create_tag(db, library_id=library_id, name="单细胞")
    en = create_tag(db, library_id=library_id, name="single-cell")

    proposals = propose_ai_duplicates(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        transport=_openai_transport([{"name": "单细胞", "tag_ids": [zh.id, en.id]}]),
        resolve=_FAKE_RESOLVE,
    )

    assert proposals[0].name == "single-cell"
