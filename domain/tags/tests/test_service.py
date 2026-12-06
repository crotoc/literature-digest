import pytest

from domain.tags.service import (
    TagDisabled,
    TagGroupDisabled,
    TagGroupNotFound,
    TagNameTaken,
    TagNotFound,
    WorkTagNotFound,
    add_tag_to_group,
    add_tag_to_work,
    aggregate_states,
    canonical_tag_key,
    canonical_tag_key_aliases,
    create_tag,
    create_tag_group,
    delete_tag,
    delete_tag_group,
    get_tag,
    get_tag_group,
    list_group_member_ids,
    list_tag_group_ids,
    list_tag_groups,
    list_tags,
    list_tags_for_work,
    list_work_ids_for_group,
    list_work_ids_for_tag,
    list_work_ids_with_ai_tags,
    list_work_ids_with_any_tag,
    list_work_tags,
    move_tag_group,
    remove_ai_tags_from_work,
    remove_tag_from_work,
    rename_tag,
    rename_tag_group,
    reorder_tags,
    set_group_members,
    set_tag_color,
    set_tag_enabled,
    set_tag_group_enabled,
    set_tag_groups,
    tag_group_ids,
)

LIBRARY = 1
OTHER_LIBRARY = 2
WORK_A = 101
WORK_B = 102
WORK_C = 103


# ── create_tag / get_tag ─────────────────────────────────────────────────


def test_create_tag_strips_name(db):
    tag = create_tag(db, library_id=LIBRARY, name="  Deep Learning  ")
    assert tag.name == "Deep Learning"


def test_create_tag_rejects_empty_name(db):
    with pytest.raises(ValueError):
        create_tag(db, library_id=LIBRARY, name="   ")


def test_create_tag_is_idempotent_for_same_name(db):
    first = create_tag(db, library_id=LIBRARY, name="Genomics")
    second = create_tag(db, library_id=LIBRARY, name="Genomics")
    assert first.id == second.id
    assert len(list_tags(db, library_id=LIBRARY)) == 1


def test_create_tag_same_name_different_library_is_separate(db):
    a = create_tag(db, library_id=LIBRARY, name="Genomics")
    b = create_tag(db, library_id=OTHER_LIBRARY, name="Genomics")
    assert a.id != b.id


def test_create_tag_appends_to_end_of_sort_order(db):
    first = create_tag(db, library_id=LIBRARY, name="First")
    second = create_tag(db, library_id=LIBRARY, name="Second")
    assert second.sort_order > first.sort_order


def test_get_tag_missing_raises(db):
    with pytest.raises(TagNotFound):
        get_tag(db, 999)


# ── rename_tag ───────────────────────────────────────────────────────────


def test_rename_tag_ok(db):
    tag = create_tag(db, library_id=LIBRARY, name="Old")
    renamed = rename_tag(db, tag.id, "New")
    assert renamed.name == "New"


def test_rename_tag_to_same_name_is_a_noop(db):
    tag = create_tag(db, library_id=LIBRARY, name="Same")
    renamed = rename_tag(db, tag.id, "Same")
    assert renamed.name == "Same"


def test_rename_tag_rejects_empty_name(db):
    tag = create_tag(db, library_id=LIBRARY, name="X")
    with pytest.raises(ValueError):
        rename_tag(db, tag.id, "   ")


def test_rename_tag_collision_raises(db):
    create_tag(db, library_id=LIBRARY, name="Taken")
    other = create_tag(db, library_id=LIBRARY, name="Other")
    with pytest.raises(TagNameTaken):
        rename_tag(db, other.id, "Taken")


def test_rename_tag_missing_raises(db):
    with pytest.raises(TagNotFound):
        rename_tag(db, 999, "New")


# ── delete_tag ───────────────────────────────────────────────────────────


def test_delete_tag_ok(db):
    tag = create_tag(db, library_id=LIBRARY, name="X")
    delete_tag(db, tag.id)
    with pytest.raises(TagNotFound):
        get_tag(db, tag.id)


def test_delete_tag_removes_work_associations(db):
    tag = create_tag(db, library_id=LIBRARY, name="X")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)
    delete_tag(db, tag.id)
    assert list_tags_for_work(db, WORK_A) == []


def test_delete_tag_missing_raises(db):
    with pytest.raises(TagNotFound):
        delete_tag(db, 999)


def test_delete_tag_does_not_affect_other_tags(db):
    kept = create_tag(db, library_id=LIBRARY, name="Kept")
    gone = create_tag(db, library_id=LIBRARY, name="Gone")
    delete_tag(db, gone.id)
    assert get_tag(db, kept.id).id == kept.id


# ── list_tags / reorder_tags ─────────────────────────────────────────────


def test_list_tags_ordered_by_sort_order(db):
    a = create_tag(db, library_id=LIBRARY, name="A")
    b = create_tag(db, library_id=LIBRARY, name="B")
    tags = list_tags(db, library_id=LIBRARY)
    assert [t.id for t in tags] == [a.id, b.id]


def test_list_tags_scoped_to_library(db):
    create_tag(db, library_id=LIBRARY, name="Mine")
    create_tag(db, library_id=OTHER_LIBRARY, name="Not mine")
    tags = list_tags(db, library_id=LIBRARY)
    assert len(tags) == 1
    assert tags[0].name == "Mine"


def test_reorder_tags_ok(db):
    a = create_tag(db, library_id=LIBRARY, name="A")
    b = create_tag(db, library_id=LIBRARY, name="B")
    c = create_tag(db, library_id=LIBRARY, name="C")

    reordered = reorder_tags(db, library_id=LIBRARY, tag_ids_in_order=[c.id, a.id, b.id])
    assert [t.id for t in reordered] == [c.id, a.id, b.id]
    assert [t.id for t in list_tags(db, library_id=LIBRARY)] == [c.id, a.id, b.id]


def test_reorder_tags_rejects_partial_set(db):
    a = create_tag(db, library_id=LIBRARY, name="A")
    create_tag(db, library_id=LIBRARY, name="B")
    with pytest.raises(ValueError):
        reorder_tags(db, library_id=LIBRARY, tag_ids_in_order=[a.id])


def test_reorder_tags_rejects_foreign_tag_id(db):
    a = create_tag(db, library_id=LIBRARY, name="A")
    other = create_tag(db, library_id=OTHER_LIBRARY, name="Other")
    with pytest.raises(ValueError):
        reorder_tags(db, library_id=LIBRARY, tag_ids_in_order=[a.id, other.id])


# ── work ↔ tag 关联 ──────────────────────────────────────────────────────


def test_add_tag_to_work_then_list_both_directions(db):
    tag = create_tag(db, library_id=LIBRARY, name="X")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)

    assert [t.id for t in list_tags_for_work(db, WORK_A)] == [tag.id]
    assert list_work_ids_for_tag(db, tag.id) == [WORK_A]


def test_add_tag_to_work_is_idempotent(db):
    tag = create_tag(db, library_id=LIBRARY, name="X")
    first = add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)
    second = add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)
    assert first.id == second.id
    assert list_work_ids_for_tag(db, tag.id) == [WORK_A]


def test_add_tag_to_work_missing_tag_raises(db):
    with pytest.raises(TagNotFound):
        add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=999)


def test_add_tag_to_work_wrong_library_raises(db):
    tag = create_tag(db, library_id=OTHER_LIBRARY, name="X")
    with pytest.raises(ValueError):
        add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)


def test_remove_tag_from_work_ok(db):
    tag = create_tag(db, library_id=LIBRARY, name="X")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)
    remove_tag_from_work(db, work_id=WORK_A, tag_id=tag.id)
    assert list_work_ids_for_tag(db, tag.id) == []


def test_remove_tag_from_work_missing_raises(db):
    tag = create_tag(db, library_id=LIBRARY, name="X")
    with pytest.raises(WorkTagNotFound):
        remove_tag_from_work(db, work_id=WORK_A, tag_id=tag.id)


def test_removing_an_orphaned_ai_tag_deletes_the_tag_itself(db):
    """★ 审 AI 的建议、不要就是真的不要：这条关联是 `origin="ai"`，摘掉之后
    全库没有别的文献在用这个标签了，标签本身也要跟着消失——不进标签池，
    以后也不会在下拉/建议里出现。和手动标签摘关联、标签保留是两条不同的
    规则（见 `remove_tag_from_work` 的文档字符串）。"""
    tag = create_tag(db, library_id=LIBRARY, name="AI 建的")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id, origin="ai")

    remove_tag_from_work(db, work_id=WORK_A, tag_id=tag.id)

    with pytest.raises(TagNotFound):
        get_tag(db, tag.id)


def test_removing_an_ai_tag_still_used_elsewhere_keeps_the_tag(db):
    """AI 碰巧选中了一个别的文献也在用的既有标签——摘掉这一篇的关联就行，
    标签本身不能删，删了会影响那篇还在用它的文献。"""
    tag = create_tag(db, library_id=LIBRARY, name="大家都用")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id, origin="ai")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_B, tag_id=tag.id, origin="manual")

    remove_tag_from_work(db, work_id=WORK_A, tag_id=tag.id)

    assert get_tag(db, tag.id).id == tag.id
    assert list_work_ids_for_tag(db, tag.id) == [WORK_B]


def test_removing_a_manual_tag_never_deletes_it_even_if_orphaned(db):
    """手动标签摘关联之后即使全库没人用了，也不删标签本身——这是自己选的
    标签，不是在审一条被拒绝的 AI 提案，和上面两条 ai-origin 测试的区别
    正是这次新规则要钉住的边界。"""
    tag = create_tag(db, library_id=LIBRARY, name="手动建的")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id, origin="manual")

    remove_tag_from_work(db, work_id=WORK_A, tag_id=tag.id)

    assert get_tag(db, tag.id).id == tag.id


# ── 三态聚合 ───────────────────────────────────────────────────────────────


def test_aggregate_states_all(db):
    tag = create_tag(db, library_id=LIBRARY, name="X")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_B, tag_id=tag.id)

    states = aggregate_states(db, library_id=LIBRARY, work_ids=[WORK_A, WORK_B])
    assert {s.tag.id: s.state for s in states} == {tag.id: "all"}


def test_aggregate_states_some(db):
    tag = create_tag(db, library_id=LIBRARY, name="X")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)

    states = aggregate_states(db, library_id=LIBRARY, work_ids=[WORK_A, WORK_B])
    assert {s.tag.id: s.state for s in states} == {tag.id: "some"}


def test_aggregate_states_none(db):
    tag = create_tag(db, library_id=LIBRARY, name="X")

    states = aggregate_states(db, library_id=LIBRARY, work_ids=[WORK_A, WORK_B])
    assert {s.tag.id: s.state for s in states} == {tag.id: "none"}


def test_aggregate_states_covers_every_tag_in_library(db):
    tag_a = create_tag(db, library_id=LIBRARY, name="A")
    tag_b = create_tag(db, library_id=LIBRARY, name="B")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag_a.id)

    states = aggregate_states(db, library_id=LIBRARY, work_ids=[WORK_A])
    assert {s.tag.id: s.state for s in states} == {tag_a.id: "all", tag_b.id: "none"}


def test_aggregate_states_empty_work_ids_is_all_none(db):
    tag = create_tag(db, library_id=LIBRARY, name="X")
    states = aggregate_states(db, library_id=LIBRARY, work_ids=[])
    assert {s.tag.id: s.state for s in states} == {tag.id: "none"}


def test_aggregate_states_mixed_three_works(db):
    """三篇文献，一个标签只打在两篇上 -> 整体是 some，不是 all。"""
    tag = create_tag(db, library_id=LIBRARY, name="X")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_B, tag_id=tag.id)

    states = aggregate_states(db, library_id=LIBRARY, work_ids=[WORK_A, WORK_B, WORK_C])
    assert {s.tag.id: s.state for s in states} == {tag.id: "some"}


# ── 标签自定义颜色 ───────────────────────────────────────────────────────


def test_new_tag_has_no_custom_color(db):
    """空串 = 没自定义 → 展示层按名字 hash 算默认配色。"""
    tag = create_tag(db, library_id=LIBRARY, name="plain")

    assert tag.color == ""


def test_set_tag_color_then_read_it_back(db):
    tag = create_tag(db, library_id=LIBRARY, name="colored")

    updated = set_tag_color(db, tag.id, color="bg-green-lt")

    assert updated.color == "bg-green-lt"
    assert get_tag(db, tag.id).color == "bg-green-lt"


def test_set_tag_color_to_empty_string_clears_it(db):
    """清空 = 回到默认配色，不是"没有颜色"。"""
    tag = create_tag(db, library_id=LIBRARY, name="cleared", color="bg-red-lt")

    assert set_tag_color(db, tag.id, color="").color == ""


def test_domain_does_not_validate_the_color_value(db):
    """本模块不认识任何 CSS——合法性是展示层的事。

    这不是漏了校验：拦在 domain 的话，以后往调色板里加一个颜色就要同时改两处，
    而展示层对不认识的值本来就会退回默认配色（见 app/shell/tagcolors）。
    """
    tag = create_tag(db, library_id=LIBRARY, name="weird")

    assert set_tag_color(db, tag.id, color="definitely-not-a-css-class").color == (
        "definitely-not-a-css-class"
    )


def test_set_tag_color_on_a_missing_tag_raises(db):
    with pytest.raises(TagNotFound):
        set_tag_color(db, 99999, color="bg-blue-lt")


# ── origin：这条关联是谁贴的 ──────────────────────────────────────────────


def test_a_fresh_link_is_manual_unless_the_ai_asks_for_it(db):
    tag = create_tag(db, library_id=LIBRARY, name="genomics")

    by_hand = add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)
    by_ai = add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_B, tag_id=tag.id, origin="ai")

    assert by_hand.origin == "manual"
    assert by_ai.origin == "ai"


def test_an_unrecognised_origin_is_rejected(db):
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    with pytest.raises(ValueError):
        add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id, origin="robot")


def test_origin_only_goes_up_a_person_outranks_the_ai(db):
    """★ 重复打同一个标签时 origin 只升不降。

    AI 贴过、用户又自己贴了一次 → manual（他明确要这个标签，以后"撤掉 AI
    加的"就不该摘走它）。反过来人贴过的、AI 再产出一次 → 还是 manual：不这么
    定的话，一次 AI 点评就能把用户自己打的标签"认领"走，然后被批量撤销顺手
    删掉——而那是不可撤销的。
    """
    tag = create_tag(db, library_id=LIBRARY, name="genomics")

    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id, origin="ai")
    assert add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id).origin == "manual"

    again = add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id, origin="ai")
    assert again.origin == "manual"


def test_list_work_tags_says_who_put_each_tag_there(db):
    mine = create_tag(db, library_id=LIBRARY, name="mine")
    theirs = create_tag(db, library_id=LIBRARY, name="theirs")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=mine.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=theirs.id, origin="ai")

    assert {link.tag_id: link.origin for link in list_work_tags(db, WORK_A)} == {
        mine.id: "manual",
        theirs.id: "ai",
    }


def test_only_ai_links_count_as_ai_tagged(db):
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_B, tag_id=tag.id, origin="ai")

    assert list_work_ids_with_ai_tags(db, library_id=LIBRARY) == {WORK_B}


def test_removing_ai_tags_leaves_the_hand_typed_ones_and_keeps_the_tags(db):
    """★ 只摘 origin == "ai"，而且摘的是**关联**不是标签。"""
    mine = create_tag(db, library_id=LIBRARY, name="mine")
    theirs = create_tag(db, library_id=LIBRARY, name="theirs")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=mine.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=theirs.id, origin="ai")

    removed = remove_ai_tags_from_work(db, work_id=WORK_A)

    assert removed == [theirs.id]
    assert [t.name for t in list_tags_for_work(db, WORK_A)] == ["mine"]
    # 标签本身还在池子里：它可能还贴在别的文献上，用户也可能还想自己用它
    assert {t.name for t in list_tags(db, library_id=LIBRARY)} == {"mine", "theirs"}


def test_removing_ai_tags_from_a_work_that_has_none_is_not_an_error(db):
    tag = create_tag(db, library_id=LIBRARY, name="mine")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)

    assert remove_ai_tags_from_work(db, work_id=WORK_A) == []


def test_unknown_is_never_treated_as_ai(db):
    """★ `unknown` 是 2026-10-21 加这一列之前那些行的回填值（见 models.py）。

    它们里头确实可能有 AI 贴的，但分不出是哪几条——所以既不进"AI 贴过"的
    计数，也不被"撤掉 AI 加的"摘走。宁可少算、少摘：这个动作不可撤销。
    """
    tag = create_tag(db, library_id=LIBRARY, name="legacy")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id, origin="unknown")

    assert list_work_ids_with_ai_tags(db, library_id=LIBRARY) == set()
    assert remove_ai_tags_from_work(db, work_id=WORK_A) == []
    assert [t.name for t in list_tags_for_work(db, WORK_A)] == ["legacy"]


# ── 标签分组（2026-10-21）─────────────────────────────────────────────────
#
# 分组是"标签多到侧栏扫不动了"才需要的东西。数据层是 `tag_group_members`
# 这张成员关系表（2026-10-22 从 `tags.group_id` 改过来的）——**一个标签可以
# 属于多个组**。代价（侧栏里一个标签会在它所属的每个组下各出现一次）和为什么
# 还是选它，写在 `domain/tags/README.md` 的「标签 vs 分组」那一节里。


def test_a_new_tag_has_no_group(db):
    """没分组是**默认状态**，不是缺数据。所以新建的标签 `group_id` 是 None，
    迁移也刻意不回填（空就是正确初值）。"""
    tag = create_tag(db, library_id=LIBRARY, name="甲")

    assert tag_group_ids(db, tag.id) == ()


def test_creating_a_group_twice_returns_the_same_group(db):
    """同名幂等，和 `create_tag` 同一条理由：这是"确保有一个叫 X 的组"，
    不是"再加一个"。AI 提案连点两次不该变成两个同名组。"""
    first = create_tag_group(db, library_id=LIBRARY, name="物种")
    again = create_tag_group(db, library_id=LIBRARY, name="物种")

    assert first.id == again.id
    assert len(list_tag_groups(db, library_id=LIBRARY)) == 1


def test_the_same_group_name_in_another_library_is_a_different_group(db):
    """分组和标签一样是**库内**的东西（`UNIQUE(library_id, name)`）。"""
    mine = create_tag_group(db, library_id=LIBRARY, name="物种")
    theirs = create_tag_group(db, library_id=OTHER_LIBRARY, name="物种")

    assert mine.id != theirs.id
    assert [g.id for g in list_tag_groups(db, library_id=LIBRARY)] == [mine.id]


def test_creating_a_group_without_a_name_is_rejected(db):
    with pytest.raises(ValueError):
        create_tag_group(db, library_id=LIBRARY, name="   ")


def test_renaming_a_group(db):
    group = create_tag_group(db, library_id=LIBRARY, name="物种")

    renamed = rename_tag_group(db, group.id, "模式生物")

    assert renamed.name == "模式生物"
    assert [g.name for g in list_tag_groups(db, library_id=LIBRARY)] == ["模式生物"]


def test_renaming_onto_an_existing_group_name_is_rejected(db):
    """撞名要照实拒掉。静默合并两个组会把用户的分堆方式改掉，而他只是想改名。"""
    create_tag_group(db, library_id=LIBRARY, name="物种")
    other = create_tag_group(db, library_id=LIBRARY, name="方法")

    with pytest.raises(TagNameTaken):
        rename_tag_group(db, other.id, "物种")


def test_renaming_an_unknown_group_raises(db):
    with pytest.raises(TagGroupNotFound):
        rename_tag_group(db, 999999, "甲")


def test_assigning_and_clearing_a_tags_group(db):
    """指派是**显式赋值**不是开关：传目标组的 id，空值 = 挪回未分组。
    这个下拉是从一屏可能已经过期的 HTML 上点的，toggle 的语义依赖"现在在哪个
    组里"，两次快点结果就取决于到达顺序。"""
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    tag = create_tag(db, library_id=LIBRARY, name="mouse")

    assert set_tag_groups(db, tag.id, group_ids=[group.id]) == (group.id,)
    assert set_tag_groups(db, tag.id, group_ids=[]) == ()


def test_assigning_a_group_from_another_library_is_rejected(db):
    """不校验的话，换一个 group_id 就能把别人库里的组挂到自己的标签上。"""
    theirs = create_tag_group(db, library_id=OTHER_LIBRARY, name="物种")
    tag = create_tag(db, library_id=LIBRARY, name="mouse")

    with pytest.raises(ValueError):
        add_tag_to_group(db, tag.id, group_id=theirs.id)


def test_assigning_an_unknown_group_raises(db):
    tag = create_tag(db, library_id=LIBRARY, name="mouse")

    with pytest.raises(TagGroupNotFound):
        add_tag_to_group(db, tag.id, group_id=999999)


def test_deleting_a_group_keeps_its_tags(db):
    """★ **删组不删标签**，和 §36.3「删模板不删小节」同一条：组里的标签回到
    「未分组」，一个都不丢。返回的是"有几个标签因此变成未分组"——提示里要把
    这个数说出来，用户才知道代价。"""
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    rat = create_tag(db, library_id=LIBRARY, name="rat")
    for tag in (mouse, rat):
        add_tag_to_group(db, tag.id, group_id=group.id)

    orphaned = delete_tag_group(db, group.id)

    assert orphaned == 2
    assert list_tag_groups(db, library_id=LIBRARY) == []
    assert {t.name for t in list_tags(db, library_id=LIBRARY)} == {"mouse", "rat"}
    assert tag_group_ids(db, mouse.id) == ()
    assert tag_group_ids(db, rat.id) == ()


def test_deleting_an_unknown_group_raises(db):
    with pytest.raises(TagGroupNotFound):
        delete_tag_group(db, 999999)


def test_groups_come_back_in_a_stable_order(db):
    """按 `(sort_order, id)` 排——只按 sort_order 的话两个相等的数谁在前面由
    数据库自己定，侧栏的顺序会跟着飘（§28.1 分页那个老 bug 同一类）。"""
    a = create_tag_group(db, library_id=LIBRARY, name="甲")
    b = create_tag_group(db, library_id=LIBRARY, name="乙")
    c = create_tag_group(db, library_id=LIBRARY, name="丙")

    assert [g.id for g in list_tag_groups(db, library_id=LIBRARY)] == [a.id, b.id, c.id]


def test_moving_a_group_changes_its_place(db):
    create_tag_group(db, library_id=LIBRARY, name="甲")
    b = create_tag_group(db, library_id=LIBRARY, name="乙")

    move_tag_group(db, b.id, direction="up")

    assert [g.name for g in list_tag_groups(db, library_id=LIBRARY)] == ["乙", "甲"]

    move_tag_group(db, b.id, direction="down")

    assert [g.name for g in list_tag_groups(db, library_id=LIBRARY)] == ["甲", "乙"]


def test_moving_the_first_group_up_does_nothing(db):
    """幂等（§39.B6）：为"你已经在最上面了"报一条错只是噪音。"""
    a = create_tag_group(db, library_id=LIBRARY, name="甲")
    create_tag_group(db, library_id=LIBRARY, name="乙")

    move_tag_group(db, a.id, direction="up")

    assert [g.name for g in list_tag_groups(db, library_id=LIBRARY)] == ["甲", "乙"]


def test_moving_works_even_when_sort_orders_collide(db):
    """★ 调序**整列重新编号**，不是和邻居交换 `sort_order`。

    那两个数很容易撞上（新建都追加、以前还能手填成一样），交换两个相等的数
    **什么都不会发生**——用户点了按钮一动不动是最糟的那种"没反应"
    （§39.B7，AI 点评模板那张卡片上踩过）。"""
    from domain.tags.models import TagGroup

    a = create_tag_group(db, library_id=LIBRARY, name="甲")
    b = create_tag_group(db, library_id=LIBRARY, name="乙")
    # 把两个 sort_order 掰成同一个数，模拟"以前能手填顺序"留下的历史数据
    for group_id in (a.id, b.id):
        db.get(TagGroup, group_id).sort_order = 5
    db.flush()

    move_tag_group(db, b.id, direction="up")

    assert [g.name for g in list_tag_groups(db, library_id=LIBRARY)] == ["乙", "甲"]


def test_moving_in_an_unknown_direction_is_rejected(db):
    group = create_tag_group(db, library_id=LIBRARY, name="甲")

    with pytest.raises(ValueError):
        move_tag_group(db, group.id, direction="sideways")


def test_moving_only_renumbers_this_librarys_groups(db):
    """重新编号只能碰这个库——跨库洗掉别人的顺序是静默的，没人会发现。"""
    mine_a = create_tag_group(db, library_id=LIBRARY, name="甲")
    create_tag_group(db, library_id=LIBRARY, name="乙")
    theirs_a = create_tag_group(db, library_id=OTHER_LIBRARY, name="丙")
    theirs_b = create_tag_group(db, library_id=OTHER_LIBRARY, name="丁")

    move_tag_group(db, mine_a.id, direction="down")

    assert [g.id for g in list_tag_groups(db, library_id=OTHER_LIBRARY)] == [
        theirs_a.id,
        theirs_b.id,
    ]


# ── list_work_ids_for_group / get_tag_group（按组筛选那条路） ──────────────


def test_a_group_is_the_union_of_its_tags_not_the_intersection(db):
    """★ **组内是 OR。** 点一个叫「物种」的组要的是"关于任何一个物种的文献"；
    取交集的话一篇得同时被 mouse 和 rat 标过才算，几乎永远是空的——那个组
    标题就成了一个点了没反应的东西。这条和 `tag_ids` 之间是 AND 正好相反，
    所以单独钉一条。
    """
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    rat = create_tag(db, library_id=LIBRARY, name="rat")
    add_tag_to_group(db, mouse.id, group_id=group.id)
    add_tag_to_group(db, rat.id, group_id=group.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=mouse.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_B, tag_id=rat.id)

    assert list_work_ids_for_group(db, group.id) == [WORK_A, WORK_B]


def test_a_work_touched_by_two_tags_of_the_same_group_is_counted_once(db):
    """侧栏那个数是"点它会得到几篇"，所以**不等于组里各标签计数之和**。"""
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    rat = create_tag(db, library_id=LIBRARY, name="rat")
    add_tag_to_group(db, mouse.id, group_id=group.id)
    add_tag_to_group(db, rat.id, group_id=group.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=mouse.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=rat.id)

    assert list_work_ids_for_group(db, group.id) == [WORK_A]


def test_a_tag_outside_the_group_does_not_come_along(db):
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    loose = create_tag(db, library_id=LIBRARY, name="单细胞")
    add_tag_to_group(db, mouse.id, group_id=group.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=mouse.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_B, tag_id=loose.id)

    assert list_work_ids_for_group(db, group.id) == [WORK_A]


def test_an_empty_group_has_no_works(db):
    """建了组、一个标签都没放进去。空集合（不是"当没筛"）才是诚实的答案。"""
    group = create_tag_group(db, library_id=LIBRARY, name="空组")

    assert list_work_ids_for_group(db, group.id) == []


def test_an_unknown_group_has_no_works_rather_than_raising(db):
    """「这个组在不在、是不是你的」是调用方用 `get_tag_group` 问的**另一个**
    问题（同 `list_work_ids_for_tag`）。这个函数只回答"标过哪些文献"。"""
    assert list_work_ids_for_group(db, 999999) == []


def test_get_tag_group_raises_for_an_unknown_id(db):
    with pytest.raises(TagGroupNotFound):
        get_tag_group(db, 999999)


# ── 停用 / 启用（2026-10-22，§46.9②）────────────────────────────────────
#
# 停用 = **打不上**，不是"打上去顺手启用"。而"打不上"在界面上靠隐藏实现
# （标签▾ 下拉里不列停用的，所以选不到），domain 这一层只负责在真有人递上来
# 的时候**拒掉**——目的不是加一道功能，是别让"关联建了而 pill 藏着"表现成
# 点了没反应。


def test_a_new_tag_is_enabled(db):
    assert create_tag(db, library_id=LIBRARY, name="甲").enabled is True


def test_a_new_group_is_enabled(db):
    assert create_tag_group(db, library_id=LIBRARY, name="物种").enabled is True


def test_set_tag_enabled_turns_it_off_and_back_on(db):
    tag = create_tag(db, library_id=LIBRARY, name="甲")

    assert set_tag_enabled(db, tag.id, enabled=False).enabled is False
    assert set_tag_enabled(db, tag.id, enabled=True).enabled is True


def test_set_tag_enabled_is_idempotent(db):
    """★ 传目标值而不是"翻一下"（§39.G2），所以连按两次是同一个结果。"""
    tag = create_tag(db, library_id=LIBRARY, name="甲")

    set_tag_enabled(db, tag.id, enabled=False)
    assert set_tag_enabled(db, tag.id, enabled=False).enabled is False


def test_set_tag_enabled_rejects_an_unknown_tag(db):
    with pytest.raises(TagNotFound):
        set_tag_enabled(db, 999, enabled=False)


def test_set_tag_group_enabled_rejects_an_unknown_group(db):
    with pytest.raises(TagGroupNotFound):
        set_tag_group_enabled(db, 999, enabled=False)


def test_list_tags_leaves_out_disabled_ones_unless_you_ask(db):
    """★ **默认不含停用的**，所以每个消费方自动是对的。

    反过来做（默认全给、让每个调用方自己过滤）的话，漏掉一处就是一个停用的
    标签又冒出来，而那没有任何报错。要看见它的地方（设置页）刻意传
    `include_disabled=True`。
    """
    kept = create_tag(db, library_id=LIBRARY, name="留着")
    gone = create_tag(db, library_id=LIBRARY, name="停掉")
    set_tag_enabled(db, gone.id, enabled=False)

    assert [t.name for t in list_tags(db, library_id=LIBRARY)] == ["留着"]
    assert [t.name for t in list_tags(db, library_id=LIBRARY, include_disabled=True)] == [
        "留着",
        "停掉",
    ]
    assert kept.id != gone.id


def test_list_tag_groups_leaves_out_disabled_ones_unless_you_ask(db):
    create_tag_group(db, library_id=LIBRARY, name="留着")
    gone = create_tag_group(db, library_id=LIBRARY, name="停掉")
    set_tag_group_enabled(db, gone.id, enabled=False)

    assert [g.name for g in list_tag_groups(db, library_id=LIBRARY)] == ["留着"]
    assert len(list_tag_groups(db, library_id=LIBRARY, include_disabled=True)) == 2


def test_a_disabled_tag_cannot_be_put_on_a_work(db):
    """★ 停用就是打不上（用户 2026-10-22：「停用就不能打这个 tag 了啊」）。"""
    tag = create_tag(db, library_id=LIBRARY, name="甲")
    set_tag_enabled(db, tag.id, enabled=False)

    with pytest.raises(TagDisabled) as excinfo:
        add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)

    # 报错里要有标签名和下一步——这条消息会原样出现在页面顶部那条横幅上
    assert "甲" in str(excinfo.value)
    assert "标签库" in str(excinfo.value)
    assert list_tags_for_work(db, WORK_A, include_disabled=True) == []


def test_putting_a_disabled_tag_on_a_work_does_not_quietly_enable_it(db):
    """★ 也**不偷偷启用回来**：那等于让一个不起眼的操作改掉一条设置。

    停用的含义只有一个——"别用它"。加一条"除了手动打的时候"的例外，这个
    状态就再也解释不清了。
    """
    tag = create_tag(db, library_id=LIBRARY, name="甲")
    set_tag_enabled(db, tag.id, enabled=False)

    with pytest.raises(TagDisabled):
        add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)

    assert get_tag(db, tag.id).enabled is False


def test_disabling_a_tag_keeps_the_links_it_already_has(db):
    """★ 停用是**可逆**的：关联一条都不动，所以不用勾确认（§10.4）。"""
    tag = create_tag(db, library_id=LIBRARY, name="甲")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)
    set_tag_enabled(db, tag.id, enabled=False)

    # 默认看不见（卡片上那个 pill 因此也藏起来了）
    assert list_tags_for_work(db, WORK_A) == []
    # 但关联还在——"搬关联"的那几处必须传 include_disabled=True，否则静默丢数据
    assert [t.name for t in list_tags_for_work(db, WORK_A, include_disabled=True)] == ["甲"]

    set_tag_enabled(db, tag.id, enabled=True)
    assert [t.name for t in list_tags_for_work(db, WORK_A)] == ["甲"]


def test_a_disabled_tag_drops_out_of_the_has_label_facet(db):
    """停用的标签不该让一篇文献算成"有标签"。"""
    tag = create_tag(db, library_id=LIBRARY, name="甲")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id)

    assert list_work_ids_with_any_tag(db, library_id=LIBRARY) == {WORK_A}

    set_tag_enabled(db, tag.id, enabled=False)
    assert list_work_ids_with_any_tag(db, library_id=LIBRARY) == set()


def test_a_disabled_tag_drops_out_of_the_ai_tagged_facet(db):
    tag = create_tag(db, library_id=LIBRARY, name="甲")
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id, origin="ai")

    assert list_work_ids_with_ai_tags(db, library_id=LIBRARY) == {WORK_A}

    set_tag_enabled(db, tag.id, enabled=False)
    assert list_work_ids_with_ai_tags(db, library_id=LIBRARY) == set()


def test_a_disabled_tag_no_longer_counts_toward_its_group(db):
    """按组筛选（§47）是组内取并集，停用的那个标签不该再往里贡献文献。"""
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    rat = create_tag(db, library_id=LIBRARY, name="rat")
    add_tag_to_group(db, mouse.id, group_id=group.id)
    add_tag_to_group(db, rat.id, group_id=group.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=mouse.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_B, tag_id=rat.id)

    assert list_work_ids_for_group(db, group.id) == [WORK_A, WORK_B]

    set_tag_enabled(db, mouse.id, enabled=False)
    assert list_work_ids_for_group(db, group.id) == [WORK_B]


def test_disabling_a_group_keeps_the_membership(db):
    """★ 停用一个分组会**连成员一起停用**（§50），但**成员关系一条都不删**。

    所以点「启用」全都回来、而且还在原来那个组里。和
    `test_disabling_a_group_disables_the_tags_in_it` 分工：那条钉"往下作用到
    成员"，这条钉"归属不动"。

    （这个测试名在 §50 之前写的是 "does not touch its members"——那是被推翻的
    那个设计，留着比删掉更坏。）
    """
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    add_tag_to_group(db, mouse.id, group_id=group.id)

    _, changed = set_tag_group_enabled(db, group.id, enabled=False)

    assert changed == 1
    still = get_tag(db, mouse.id)
    assert tag_group_ids(db, mouse.id) == (group.id,), "归属不动——启用回来还在原来那个组里"
    assert still.enabled is False, "★ 组上的开关是对成员的批量赋值"
    # 停用了就打不上（和单独停用一个标签完全一样的那条路）
    with pytest.raises(TagDisabled):
        add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=mouse.id)
    assert TagGroupDisabled is not None  # 这个异常类型给上层用（筛选时要拒掉）


def test_moving_an_existing_link_may_carry_a_disabled_tag(db):
    """★ `allow_disabled=True` 是给**搬关联**用的，不是绕过检查的开关。

    合并标签 / 合并两篇文献 / 复制一篇文献这三条路搬的是库里**已经存在**的
    关联；拒掉它们只会静默丢数据（和 origin 必须继承是同一件事，§45.4）。
    这条缺陷是写测试时抓到的——三条路当时都会直接抛 `TagDisabled`。
    """
    tag = create_tag(db, library_id=LIBRARY, name="甲")
    set_tag_enabled(db, tag.id, enabled=False)

    link = add_tag_to_work(
        db, library_id=LIBRARY, work_id=WORK_A, tag_id=tag.id, allow_disabled=True
    )

    assert link.tag_id == tag.id
    # 默认那条路照旧拒——"新声明"和"搬关联"是两件事
    with pytest.raises(TagDisabled):
        add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_B, tag_id=tag.id)


# ── ★ 分组是长在标签上面的一层「超功能」（2026-10-22）──────────────────────
#
# 用户："我停用了组之后，上面的 tag 没有被停用。" 加上"标签组应该是一个超功能，
# 别标签组功能坏了也影响标签的功能"。于是关系定成**单向**的，下面四条分别钉住
# 这一向的两头。


def test_disabling_a_group_disables_the_tags_in_it(db):
    """★ 组上的开关是对**当前成员**的批量赋值，真写进每个 `Tag.enabled`。"""
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    rat = create_tag(db, library_id=LIBRARY, name="rat")
    loose = create_tag(db, library_id=LIBRARY, name="没分组的")
    for tag in (mouse, rat):
        add_tag_to_group(db, tag.id, group_id=group.id)

    _, changed = set_tag_group_enabled(db, group.id, enabled=False)

    assert changed == 2
    assert get_tag(db, mouse.id).enabled is False
    assert get_tag(db, rat.id).enabled is False
    assert get_tag(db, loose.id).enabled is True, "组外的标签一个都别碰"
    # 停用的标签默认就从标签列表里消失了（和单独停用完全同一条路）
    assert [t.name for t in list_tags(db, library_id=LIBRARY)] == ["没分组的"]


def test_enabling_a_group_brings_its_tags_back(db):
    """★ 对称：启用整组 = 成员全启用。归属一直没动，所以它们回到原来那个组里。"""
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    add_tag_to_group(db, mouse.id, group_id=group.id)
    set_tag_group_enabled(db, group.id, enabled=False)

    _, changed = set_tag_group_enabled(db, group.id, enabled=True)

    assert changed == 1
    back = get_tag(db, mouse.id)
    assert back.enabled is True
    assert tag_group_ids(db, mouse.id) == (group.id,)


def test_the_cascade_only_counts_the_tags_it_actually_changed(db):
    """幂等：已经是目标状态的成员不计数（提示里那个数要是实话）。"""
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    rat = create_tag(db, library_id=LIBRARY, name="rat")
    for tag in (mouse, rat):
        add_tag_to_group(db, tag.id, group_id=group.id)
    set_tag_enabled(db, rat.id, enabled=False)          # 这一个本来就停着

    _, changed = set_tag_group_enabled(db, group.id, enabled=False)
    assert changed == 1

    _, again = set_tag_group_enabled(db, group.id, enabled=False)
    assert again == 0, "再点一次什么都没改"


def test_a_tag_never_asks_its_group_whether_it_is_usable(db):
    """★★ 反过来不成立：分组这一层坏掉**带不坏标签**。

    用户要的"别标签组功能坏了也影响标签的功能"就是这一条。做法是让"能不能用"
    只有一个住处（`Tag.enabled`）——组停用、组被删、`group_id` 指向一条不存在
    的组，三种情况下标签都照样能用、照样列出来。
    """
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    add_tag_to_group(db, mouse.id, group_id=group.id)

    # ① 组停用、但成员被单独启用回来 → 照样能用（不去问组）
    set_tag_group_enabled(db, group.id, enabled=False)
    set_tag_enabled(db, mouse.id, enabled=True)
    assert [t.name for t in list_tags(db, library_id=LIBRARY)] == ["mouse"]
    add_tag_to_work(db, library_id=LIBRARY, work_id=WORK_A, tag_id=mouse.id)
    assert [t.name for t in list_tags_for_work(db, WORK_A)] == ["mouse"]

    # ② 把组删掉 → 标签还在、还能用，只是回到「未分组」
    delete_tag_group(db, group.id)
    survivor = get_tag(db, mouse.id)
    assert survivor.enabled is True
    assert tag_group_ids(db, mouse.id) == ()
    assert [t.name for t in list_tags(db, library_id=LIBRARY)] == ["mouse"]


# ── ★ 一个标签可以属于多个组（2026-10-22）────────────────────────────────
#
# 用户："你要补上多对多啊亲，这个很重要。我错误的拒绝了这个选择。"
# 下面这几条钉的是**那三条代价**（README 里列着的）——它们不是 bug，是选这条路
# 的账单，所以要有测试把它们写死，免得下一个人当成 bug 去"修"。


def test_a_tag_can_belong_to_several_groups(db):
    """最基本的那一条：加进两个组，两边都认它。"""
    species = create_tag_group(db, library_id=LIBRARY, name="物种")
    models = create_tag_group(db, library_id=LIBRARY, name="模式生物")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")

    add_tag_to_group(db, mouse.id, group_id=species.id)
    add_tag_to_group(db, mouse.id, group_id=models.id)

    assert tag_group_ids(db, mouse.id) == (species.id, models.id)
    members = list_group_member_ids(db, library_id=LIBRARY)
    assert members[species.id] == (mouse.id,)
    assert members[models.id] == (mouse.id,)


def test_adding_a_tag_to_the_same_group_twice_changes_nothing(db):
    """幂等。AI 提案落地和用户在两个面板上各勾一次都会走到这儿。"""
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")

    add_tag_to_group(db, mouse.id, group_id=group.id)
    add_tag_to_group(db, mouse.id, group_id=group.id)

    assert tag_group_ids(db, mouse.id) == (group.id,)
    assert list_group_member_ids(db, library_id=LIBRARY)[group.id] == (mouse.id,)


def test_putting_a_tag_in_one_group_does_not_take_it_out_of_another(db):
    """★ 这就是多对多买到的那个能力。一对多时代"放进 A"顺带把它从 B 里挪走了。"""
    species = create_tag_group(db, library_id=LIBRARY, name="物种")
    models = create_tag_group(db, library_id=LIBRARY, name="模式生物")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    add_tag_to_group(db, mouse.id, group_id=species.id)

    add_tag_to_group(db, mouse.id, group_id=models.id)

    assert species.id in tag_group_ids(db, mouse.id), "还在「物种」里"


def test_disabling_one_group_also_disables_a_tag_shared_with_another(db):
    """★★ 多对多那三条代价里的第三条，而且是最该被写下来的一条。

    `mouse` 同时在「物种」和「模式生物」里。停用「物种」会把它停掉——于是
    「模式生物」那一堆里也看不见它了，尽管用户没碰过那个组。

    没有更好的答案：要么级联（这条），要么组上那个开关对共享标签不生效——
    后者更难解释（"我停用了这个组，为什么里面还有标签在用？"）。
    """
    species = create_tag_group(db, library_id=LIBRARY, name="物种")
    models = create_tag_group(db, library_id=LIBRARY, name="模式生物")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    for group in (species, models):
        add_tag_to_group(db, mouse.id, group_id=group.id)

    _, changed = set_tag_group_enabled(db, species.id, enabled=False)

    assert changed == 1
    assert get_tag(db, mouse.id).enabled is False
    assert list_tag_groups(db, library_id=LIBRARY)[0].id == models.id, "另一个组自己还启用着"
    assert tag_group_ids(db, mouse.id) == (species.id, models.id), "两边的归属都没动"


def test_deleting_one_group_leaves_the_tag_in_the_other(db):
    """删一个组只删**这个组**的成员关系行。标签和它在别处的归属一点没碰。"""
    species = create_tag_group(db, library_id=LIBRARY, name="物种")
    models = create_tag_group(db, library_id=LIBRARY, name="模式生物")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    for group in (species, models):
        add_tag_to_group(db, mouse.id, group_id=group.id)

    left = delete_tag_group(db, species.id)

    assert left == 1, "这个数是「有几个标签退出了这个组」，不是「回到未分组」"
    assert tag_group_ids(db, mouse.id) == (models.id,)
    assert get_tag(db, mouse.id).enabled is True


def test_set_tag_groups_replaces_the_whole_set(db):
    """★ 传全集，不是加一个/减一个：同一个请求重放两次结果一样。"""
    a = create_tag_group(db, library_id=LIBRARY, name="甲组")
    b = create_tag_group(db, library_id=LIBRARY, name="乙组")
    c = create_tag_group(db, library_id=LIBRARY, name="丙组")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    set_tag_groups(db, mouse.id, group_ids=[a.id, b.id])

    assert set_tag_groups(db, mouse.id, group_ids=[b.id, c.id]) == (b.id, c.id)
    assert set_tag_groups(db, mouse.id, group_ids=[b.id, c.id]) == (b.id, c.id), "重放一样"


def test_set_tag_groups_collapses_duplicates(db):
    """页面不会这么发，但过期的表单和脚本会。"""
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")

    assert set_tag_groups(db, mouse.id, group_ids=[group.id, group.id]) == (group.id,)


def test_set_group_members_says_how_many_came_and_went(db):
    """反过来那个面板。返回 `(加进来几个, 摘出去几个)`——页面拿它写提示。"""
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    rat = create_tag(db, library_id=LIBRARY, name="rat")
    human = create_tag(db, library_id=LIBRARY, name="human")
    add_tag_to_group(db, mouse.id, group_id=group.id)

    added, removed = set_group_members(db, group.id, tag_ids=[rat.id, human.id])

    assert (added, removed) == (2, 1)
    assert list_group_member_ids(db, library_id=LIBRARY)[group.id] == (rat.id, human.id)
    assert tag_group_ids(db, mouse.id) == ()


def test_set_group_members_with_nothing_empties_the_group(db):
    """★ 全都取消勾 = 清空。页面那边靠一个隐藏标记把它和"没带成员区的表单"
    分开（§48.6），而这一层照实执行。"""
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    add_tag_to_group(db, mouse.id, group_id=group.id)

    assert set_group_members(db, group.id, tag_ids=[]) == (0, 1)
    assert list_group_member_ids(db, library_id=LIBRARY) == {}


def test_set_group_members_only_touches_this_group(db):
    """编辑甲组不可能把乙组清空——作用范围只有"这个组的成员关系行"。"""
    a = create_tag_group(db, library_id=LIBRARY, name="甲组")
    b = create_tag_group(db, library_id=LIBRARY, name="乙组")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    rat = create_tag(db, library_id=LIBRARY, name="rat")
    add_tag_to_group(db, mouse.id, group_id=a.id)
    add_tag_to_group(db, rat.id, group_id=b.id)

    set_group_members(db, a.id, tag_ids=[])

    assert list_group_member_ids(db, library_id=LIBRARY)[b.id] == (rat.id,)


def test_a_group_cannot_take_a_tag_from_another_library(db):
    """不校验的话，换个 id 就能把别人库里的标签挂进自己的组。"""
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    theirs = create_tag(db, library_id=OTHER_LIBRARY, name="mouse")

    with pytest.raises(ValueError):
        set_group_members(db, group.id, tag_ids=[theirs.id])
    with pytest.raises(ValueError):
        add_tag_to_group(db, theirs.id, group_id=group.id)


def test_tag_group_ids_follows_the_group_order(db):
    """标签行上那串组名要按组自己的显示顺序，不是按"什么时候加进去的"。"""
    first = create_tag_group(db, library_id=LIBRARY, name="先建的")
    second = create_tag_group(db, library_id=LIBRARY, name="后建的")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    add_tag_to_group(db, mouse.id, group_id=second.id)   # 刻意反着加
    add_tag_to_group(db, mouse.id, group_id=first.id)

    assert tag_group_ids(db, mouse.id) == (first.id, second.id)
    assert list_tag_group_ids(db, library_id=LIBRARY)[mouse.id] == (first.id, second.id)


def test_the_member_map_includes_disabled_tags(db):
    """★ 停用的标签也在成员映射里：设置页要看得到它还在组里，才能把它摘出去。
    侧栏那边自己按 `list_tags`（默认不含停用的）过滤（`context.py`）。"""
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    add_tag_to_group(db, mouse.id, group_id=group.id)
    set_tag_enabled(db, mouse.id, enabled=False)

    assert list_group_member_ids(db, library_id=LIBRARY)[group.id] == (mouse.id,)


def test_the_member_maps_do_not_leak_across_libraries(db):
    mine = create_tag_group(db, library_id=LIBRARY, name="物种")
    theirs = create_tag_group(db, library_id=OTHER_LIBRARY, name="物种")
    mouse = create_tag(db, library_id=LIBRARY, name="mouse")
    their_tag = create_tag(db, library_id=OTHER_LIBRARY, name="mouse")
    add_tag_to_group(db, mouse.id, group_id=mine.id)
    add_tag_to_group(db, their_tag.id, group_id=theirs.id)

    assert list_group_member_ids(db, library_id=LIBRARY) == {mine.id: (mouse.id,)}
    assert list_tag_group_ids(db, library_id=LIBRARY) == {mouse.id: (mine.id,)}


# ── canonical_tag_key ─────────────────────────────────────────────────────
#
# 2026-10-26 从 features/ai_enrichment 搬过来的：第二个消费方出现了（导入
# Zotero 的 keywords 也要问「库里已经有一个只差大小写的标签吗」），而
# features 之间不许互相 import。


def test_canonical_tag_key_collapses_case_and_the_three_word_separators():
    keys = {
        canonical_tag_key(name)
        for name in ("Single Cell", "single-cell", "single_cell", "SINGLECELL", "Single  Cell")
    }
    assert len(keys) == 1, keys


def test_canonical_tag_key_keeps_different_words_apart():
    assert canonical_tag_key("single-cell") != canonical_tag_key("single-cells")


def test_canonical_tag_key_is_not_the_tags_identity(db):
    """★ 这个键只回答"算不算同一个写法"。`Tag.name` 的唯一性仍然是**大小写
    敏感的精确匹配**——`create_tag` 的幂等靠 `Tag.name == name`，所以同键但
    不同写法的两个名字会**各建一个标签**，由调用方决定要不要对齐。

    这一条钉住的是"搬家没有顺手改掉身份判定"：真要是哪天 `create_tag` 改成
    按这个键去重，上面两条照样全绿，而用户会突然发现自己手动建的 `CRISPR`
    和 `crispr` 被合并了——那是不可撤销的。
    """
    assert canonical_tag_key("CRISPR") == canonical_tag_key("crispr")
    first = create_tag(db, library_id=LIBRARY, name="CRISPR")
    second = create_tag(db, library_id=LIBRARY, name="crispr")
    assert first.id != second.id


# ── canonical_tag_key_aliases ────────────────────────────────────────────
#
# `canonical_tag_key` 刻意不认单复数（上面
# `test_canonical_tag_key_keeps_different_words_apart` 钉住了这一点）——
# 这个函数是给"对齐时多认一下单复数"用的另一个口子，不改 `canonical_tag_key`
# 本身的语义。


def test_canonical_tag_key_aliases_includes_the_plural_form():
    assert "biomarkers" in canonical_tag_key_aliases("biomarker")


def test_canonical_tag_key_aliases_includes_the_singular_form():
    assert "biomarker" in canonical_tag_key_aliases("biomarkers")


def test_canonical_tag_key_aliases_strips_the_es_suffix():
    """`box` → `boxes` 这种结尾本来就是 s/x/ch/sh 的词，复数是加 `es` 不是
    加 `s`——不是这个函数处理的"简单变化"，所以只保证**从复数反推单数**
    这一个方向（`boxes` 的 alias 里有 `box`），不保证反过来（`box` 的 alias
    里没有 `boxes`，因为那条规则不是"结尾加一个 s"）。宁可漏判也不乱并。
    """
    assert "box" in canonical_tag_key_aliases("boxes")


def test_canonical_tag_key_aliases_does_not_merge_unrelated_words():
    assert set(canonical_tag_key_aliases("bus")).isdisjoint(canonical_tag_key_aliases("bug"))
