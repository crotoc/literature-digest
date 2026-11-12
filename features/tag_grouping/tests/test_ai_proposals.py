import json

import httpx
import pytest

from domain.tags import create_tag
from features.tag_grouping import (
    MAX_CLUSTER_SIZE,
    MAX_GROUP_SIZE,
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


def test_propose_ai_groups_drops_single_tag_clusters(db, library_id):
    _pad_pool(db, library_id)
    a = create_tag(db, library_id=library_id, name="neuro")

    transport = _openai_transport([{"name": "单个标签凑不成组", "tag_ids": [a.id]}])

    proposals = propose_ai_groups(
        db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    assert proposals == []


def test_propose_ai_groups_returns_empty_when_fewer_than_two_tags_exist(db, library_id):
    create_tag(db, library_id=library_id, name="only-one")

    proposals = propose_ai_groups(
        db, library_id=library_id, provider="openai_compat", model="gpt-4o-mini", api_key="sk-test",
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


def test_propose_ai_groups_rejects_unsupported_provider(db, library_id):
    _pad_pool(db, library_id)
    create_tag(db, library_id=library_id, name="a")
    create_tag(db, library_id=library_id, name="b")

    with pytest.raises(TagGroupingError):
        propose_ai_groups(db, library_id=library_id, provider="deepseek", model="x", api_key="x")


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


def test_a_merge_cluster_exactly_at_the_limit_is_kept(db, library_id):
    """上限是"还算可信"的那一侧，不是排除掉——同一个概念有 6 种写法是有可能的。"""
    ids = [
        create_tag(db, library_id=library_id, name=f"t{i}").id
        for i in range(MAX_CLUSTER_SIZE)
    ]

    proposals = propose_ai_duplicates(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        transport=_openai_transport([{"name": "t0", "tag_ids": ids}]),
        resolve=_FAKE_RESOLVE,
    )

    assert len(proposals) == 1
    assert len(proposals[0].tag_ids) == MAX_CLUSTER_SIZE


def test_a_group_may_hold_far_more_tags_than_a_merge_cluster(db, library_id):
    """★ 同一组 7 个标签：合并那条路会丢掉（像在建分类树），分组这条路留着。

    这是两个上限存在的全部理由。要是这里也用 MAX_CLUSTER_SIZE，"把侧栏上百个
    标签分成几个大桶"这件事根本做不到——而那正是分组的用途。"""
    _pad_pool(db, library_id)
    ids = [
        create_tag(db, library_id=library_id, name=f"t{i}").id
        for i in range(MAX_CLUSTER_SIZE + 1)
    ]

    proposals = propose_ai_groups(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        transport=_openai_transport([{"name": "疾病", "tag_ids": ids}]),
        resolve=_FAKE_RESOLVE,
    )

    assert len(proposals) == 1
    assert len(proposals[0].tag_ids) == MAX_CLUSTER_SIZE + 1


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


def test_an_oversized_group_is_still_dropped(db, library_id):
    """分组的上限宽，但不是没有：一个装了二十几个标签的桶已经不像桶了。"""
    ids = [
        create_tag(db, library_id=library_id, name=f"t{i}").id
        for i in range(MAX_GROUP_SIZE + 1)
    ]

    proposals = propose_ai_groups(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        transport=_openai_transport([{"name": "什么都有", "tag_ids": ids}]),
        resolve=_FAKE_RESOLVE,
    )

    assert proposals == []


def test_the_merge_prompt_tells_the_model_what_merging_destroys(db, library_id):
    """★ 这一条钉的是提示词本身。它问的必须是"哪些标签是同一个东西的不同写法"，
    不是"哪些标签是一类的"——后者会让模型去建分类树（`cancer` + `diabetes` →
    `疾病`），而这个按钮做的是不可逆合并（用户 2026-10-20 反馈"结果很不好"）。
    提示词里必须说清合并会毁掉什么，否则换个人改提示词时很容易又退回去。"""
    from features.tag_grouping.service import _DUPLICATE_SYSTEM_PROMPT, _system_prompt

    prompt = _system_prompt(_DUPLICATE_SYSTEM_PROMPT, "en")
    assert "合并成一个标签" in prompt
    assert "不可逆" in prompt
    assert "空列表" in prompt                      # 没有就返回空，别凑数
    assert str(MAX_CLUSTER_SIZE) in prompt         # 每组 2 到 6 个
    # 组名只能抄组内已有的某一个——合并之后活下来的必须是一个真名字
    assert "原样抄这一组里已有的某一个标签名" in prompt


def test_the_group_prompt_says_nothing_gets_destroyed(db, library_id):
    """★ 和上面那条正好相反，而这正是 §34.1 那笔债的还款。

    分组可逆（建个桶、把标签放进去，标签和文献一个都不动），所以这条提示词
    **必须**说清"不会丢"并明确允许上层组名；要是有人把合并那套话抄过来，
    模型就会回到"宁少勿多、只找同义词"，分组功能跟着废掉。"""
    from features.tag_grouping.service import (
        _GROUP_PREFER_RULES,
        _GROUP_SYSTEM_PROMPT,
        _system_prompt,
    )

    prompt = _system_prompt(_GROUP_SYSTEM_PROMPT, "en", _GROUP_PREFER_RULES, MAX_GROUP_SIZE)
    assert "把这几个标签放进那个分组" in prompt
    assert "否则新建一个" in prompt
    assert "不改名、不合并、不会丢" in prompt
    assert "可以是一个组里没出现过的上层名字" in prompt
    assert str(MAX_GROUP_SIZE) in prompt
    # 反过来：合并那套话一句都不该出现在这里
    assert "不可逆" not in prompt
    assert "合并成一个标签" not in prompt


def test_the_tag_listing_tells_the_model_how_many_works_use_each_tag(db, library_id):
    """篇数是有用的信号：一个只用在 1 篇上、名字又和某个用在很多篇上的标签
    几乎一样的，基本就是手滑打错的那次。"""
    from domain.tags import add_tag_to_work
    from domain.works import create_work

    _pad_pool(db, library_id)
    work = create_work(db, library_id=library_id, title="A").id
    busy = create_tag(db, library_id=library_id, name="busy-tag")
    create_tag(db, library_id=library_id, name="lonely-tag")
    add_tag_to_work(db, library_id=library_id, work_id=work, tag_id=busy.id)

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        # 请求体是 `ensure_ascii` 的 JSON，中文在里面是 \uXXXX——在原始字节里
        # 搜中文永远搜不到，要先解析回来。
        seen["sent"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"clusters": []}'}}]})

    propose_ai_groups(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        transport=httpx.MockTransport(handler), resolve=_FAKE_RESOLVE,
    )

    listing = "\n".join(m["content"] for m in seen["sent"]["messages"])
    assert "busy-tag（用在 1 篇文献上）" in listing
    assert "lonely-tag（用在 0 篇文献上）" in listing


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


def test_the_merged_name_follows_a_chinese_preference(db, library_id):
    zh = create_tag(db, library_id=library_id, name="单细胞")
    en = create_tag(db, library_id=library_id, name="single-cell")

    proposals = propose_ai_duplicates(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        prefer_language="zh",
        transport=_openai_transport([{"name": "single-cell", "tag_ids": [zh.id, en.id]}]),
        resolve=_FAKE_RESOLVE,
    )

    assert proposals[0].name == "单细胞"


def test_a_merge_cluster_with_no_name_in_the_preferred_language_keeps_what_the_model_picked(db, library_id):
    """一组里根本没有符合偏好的写法时，留着模型挑的那个——合并仍然是对的，
    只是名字是中文的而已。**绝不另造一个名字**。"""
    a = create_tag(db, library_id=library_id, name="单细胞")
    b = create_tag(db, library_id=library_id, name="单细胞测序")

    proposals = propose_ai_duplicates(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        transport=_openai_transport([{"name": "单细胞", "tag_ids": [a.id, b.id]}]),
        resolve=_FAKE_RESOLVE,
    )

    assert proposals[0].name == "单细胞"


def test_a_group_name_is_never_rewritten_to_a_member_name(db, library_id):
    """★★ 分组这条路**不跑** `_prefer_name`，哪怕组里正好有一个符合语言偏好的
    标签名。

    这一条看着像在放弃一道护栏，其实是在挡一个更坏的后果：一个叫「物种」的组
    装着 mouse/rat/human 时，"改写成组内符合偏好的那个名字"会把它变成「mouse」
    ——组名从此在说谎。分组这边**没有**本地可执行的语言护栏（翻译不了），所以
    语言偏好只能是提示词里的一条请求，和 §36.1 选英文时"丢掉中文标签但不翻译"
    是同一个诚实的降级。"""
    _pad_pool(db, library_id)
    create_tag(db, library_id=library_id, name="mouse")
    rat = create_tag(db, library_id=library_id, name="rat")
    human = create_tag(db, library_id=library_id, name="human")

    proposals = propose_ai_groups(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        # 偏好英文，而组里 rat/human 都是英文——护栏一旦跑起来就会把组名换掉
        transport=_openai_transport([{"name": "物种", "tag_ids": [rat.id, human.id]}]),
        resolve=_FAKE_RESOLVE,
    )

    assert proposals[0].name == "物种"


def test_the_merge_prompt_says_which_language_wins(db, library_id):
    """提示词里必须有这一条，否则模型挑名字时没有倾向，全靠代码那道护栏兜。"""
    from features.tag_grouping.service import _DUPLICATE_SYSTEM_PROMPT, _system_prompt

    assert "选英文那一个" in _system_prompt(_DUPLICATE_SYSTEM_PROMPT, "en")
    assert "选中文那一个" in _system_prompt(_DUPLICATE_SYSTEM_PROMPT, "zh")
    # 认不出来的值退回默认（英文），不要炸
    assert "选英文那一个" in _system_prompt(_DUPLICATE_SYSTEM_PROMPT, "klingon")


def test_the_group_prompt_says_which_language_to_name_groups_in(db, library_id):
    """分组这边的语言偏好措辞不一样——它说的是"组名用英文"，不是"选组里英文
    那一个"（组名可以不是组里任何一个名字）。这是提示词唯一的住处：代码那边
    **故意**没有执行，见 `test_a_group_name_is_never_rewritten_to_a_member_name`。"""
    from features.tag_grouping.service import (
        _GROUP_PREFER_RULES,
        _GROUP_SYSTEM_PROMPT,
        _system_prompt,
    )

    def rendered(language: str) -> str:
        return _system_prompt(_GROUP_SYSTEM_PROMPT, language, _GROUP_PREFER_RULES, MAX_GROUP_SIZE)

    assert "组名用**英文**" in rendered("en")
    assert "组名用**中文**" in rendered("zh")
    assert "组名用**英文**" in rendered("klingon")


# ── 「建议分组」把已有的分组发过去（2026-10-22）──────────────────────────────
#
# 用户："propose_ai_groups 显然要把已有的组发过去啊，这样才能准确的做分类。
# 而且也要写明一个标签可以多个组，但是不要强行分组，不合适就不分组。"


def _capture_request(clusters: list[dict]):
    """既回一份提案，又把发出去的那个请求体留下来给断言看。"""
    seen: list[dict] = []
    content = json.dumps({"clusters": clusters})

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler), seen


def test_the_grouping_request_carries_the_groups_that_already_exist(db, library_id):
    """★ 不发已有的组，模型只能从零划分，于是每次都另起一批近义的新组名，
    用户已经建好的那几个组永远长不大。

    连**成员标签名**一起发：只给组名的话，模型看不出「方法」这个组里装的是
    测序方法还是统计方法，照样会另起一个新的。
    """
    from domain.tags import add_tag_to_group, create_tag_group

    _pad_pool(db, library_id)
    mouse = create_tag(db, library_id=library_id, name="mouse")
    species = create_tag_group(db, library_id=library_id, name="物种")
    create_tag_group(db, library_id=library_id, name="还空着的组")
    add_tag_to_group(db, mouse.id, group_id=species.id)
    transport, seen = _capture_request([])

    propose_ai_groups(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    # 同样只看用户消息——不然这条断言会被系统提示词里那句规则蒙过去。
    sent = json.dumps(
        [m for m in seen[0]["messages"] if m["role"] == "user"], ensure_ascii=False
    )
    assert "已有的分组" in sent
    assert "物种：mouse" in sent
    assert "还空着的组：（还是空的）" in sent, "空组最该被用上——它正等着填"
    assert "原样照抄" in sent, "同名才会落到同一个分组上"
    assert "物种" in sent and "mouse" in sent


def test_the_grouping_request_says_nothing_about_groups_when_there_are_none(db, library_id):
    """一个组都没有时不加那一段——那只是多一句模型要读的话，而它本来就在
    做从零划分。"""
    _pad_pool(db, library_id)
    transport, seen = _capture_request([])

    propose_ai_groups(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        transport=transport, resolve=_FAKE_RESOLVE,
    )

    # ★ 只看**用户消息**：系统提示词里那条规则本身就提到了「已有的分组」
    # （"上面如果给了…就原样照抄"），拿整个请求体去搜永远命中。
    user = json.dumps(
        [m for m in seen[0]["messages"] if m["role"] == "user"], ensure_ascii=False
    )
    assert "已有的分组" not in user


def test_the_grouping_prompt_allows_a_tag_in_several_groups_and_forbids_forcing(db, library_id):
    """★ 提示词本身。三件事都要在里面：一个标签可以属于多个组、想加进已有的
    组就照抄原名、**不合适就不分组**（宁可返回空列表）。

    下一个人改提示词时很容易把"一个标签只能属于一个分组"那句话写回去——
    多对多（2026-10-22）落地之后那句话是错的，这条断言是拦它的。
    """
    from features.tag_grouping.service import (
        _GROUP_PREFER_RULES,
        _GROUP_SYSTEM_PROMPT,
        MAX_GROUP_SIZE,
        _system_prompt,
    )

    prompt = _system_prompt(
        _GROUP_SYSTEM_PROMPT, "en", _GROUP_PREFER_RULES, MAX_GROUP_SIZE
    )

    assert "可以同时属于多个分组" in prompt
    assert "只能属于一个分组" not in prompt, "多对多之后这句话是错的"
    assert "原样照抄那个组名" in prompt
    assert "归不进去的就别硬塞" in prompt
    assert "返回空列表" in prompt


def test_the_same_tag_may_appear_in_two_proposed_groups(db, library_id):
    """★ 分组那条路放开了"一个标签最多被一组占用"那道护栏——多对多之后一个
    标签本来就可以属于几个组，拦掉它等于把刚要回来的那个能力又关掉。"""
    _pad_pool(db, library_id)
    mouse = create_tag(db, library_id=library_id, name="mouse")
    rat = create_tag(db, library_id=library_id, name="rat")
    human = create_tag(db, library_id=library_id, name="human")

    proposals = propose_ai_groups(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        transport=_openai_transport([
            {"name": "物种", "tag_ids": [mouse.id, rat.id, human.id]},
            {"name": "模式生物", "tag_ids": [mouse.id, rat.id]},
        ]),
        resolve=_FAKE_RESOLVE,
    )

    assert [p.name for p in proposals] == ["物种", "模式生物"]
    assert mouse.id in proposals[0].tag_ids and mouse.id in proposals[1].tag_ids


def test_two_proposed_groups_with_the_same_name_are_collapsed(db, library_id):
    """放开 claimed 之后模型可能吐两组同名的。而「确认分组」是按**名字**落地的
    （`create_tag_group` 同名幂等），页面上摆两张写着同一个组名的卡片只会让人
    以为自己点错了。"""
    _pad_pool(db, library_id)
    mouse = create_tag(db, library_id=library_id, name="mouse")
    rat = create_tag(db, library_id=library_id, name="rat")
    fly = create_tag(db, library_id=library_id, name="fly")

    proposals = propose_ai_groups(
        db, library_id=library_id, provider="openai_compat", model="m", api_key="k",
        transport=_openai_transport([
            {"name": "物种", "tag_ids": [mouse.id, rat.id]},
            {"name": "物种", "tag_ids": [fly.id, mouse.id]},
        ]),
        resolve=_FAKE_RESOLVE,
    )

    assert [p.name for p in proposals] == ["物种"]
