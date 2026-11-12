"""「AI 建议分组」点「确认分组」之后真正发生的事。

和 `merge_tags` 并排看才看得清这一轮的全部意思：同一个按钮形状、同一份提案
格式，但一边是建个桶把标签放进去（可逆、标签一个不动），另一边是把标签合并
掉（不可逆）。§34.1 那笔债就是这两件事曾经共用一条路由。
"""

import pytest

from domain.tags import (
    add_tag_to_work,
    create_tag,
    create_tag_group,
    list_tag_groups,
    list_tags,
    list_tags_for_work,
    tag_group_ids,
)
from domain.works import create_work
from features.tag_grouping import apply_tag_groups


def test_applying_a_proposal_creates_the_group_and_fills_it(db, library_id):
    mouse = create_tag(db, library_id=library_id, name="mouse")
    rat = create_tag(db, library_id=library_id, name="rat")

    group = apply_tag_groups(db, library_id=library_id, name="物种", tag_ids=[mouse.id, rat.id])

    assert group.name == "物种"
    assert [g.id for g in list_tag_groups(db, library_id=library_id)] == [group.id]
    assert {t.name: tag_group_ids(db, t.id) for t in list_tags(db, library_id=library_id)} == {
        "mouse": (group.id,),
        "rat": (group.id,),
    }


def test_applying_a_proposal_does_not_touch_the_tags_or_the_works(db, library_id):
    """★ 这是分组和合并的**全部**区别：标签一个没少、名字没变、文献上挂的
    标签也一点不变。所以这个按钮不需要二次确认，而「确认合并」需要。"""
    work = create_work(db, library_id=library_id, title="A").id
    mouse = create_tag(db, library_id=library_id, name="mouse")
    rat = create_tag(db, library_id=library_id, name="rat")
    for tag in (mouse, rat):
        add_tag_to_work(db, library_id=library_id, work_id=work, tag_id=tag.id)

    apply_tag_groups(db, library_id=library_id, name="物种", tag_ids=[mouse.id, rat.id])

    assert sorted(t.name for t in list_tags(db, library_id=library_id)) == ["mouse", "rat"]
    assert sorted(t.name for t in list_tags_for_work(db, work)) == ["mouse", "rat"]


def test_applying_the_same_group_name_twice_adds_to_the_existing_group(db, library_id):
    """同名就是同一个组（`create_tag_group` 幂等）。一份提案里连点两条
    「确认分组」、或者刷新之后再点一次，不该冒出两个同名组。"""
    mouse = create_tag(db, library_id=library_id, name="mouse")
    rat = create_tag(db, library_id=library_id, name="rat")

    first = apply_tag_groups(db, library_id=library_id, name="物种", tag_ids=[mouse.id])
    again = apply_tag_groups(db, library_id=library_id, name="物种", tag_ids=[rat.id])

    assert first.id == again.id
    assert len(list_tag_groups(db, library_id=library_id)) == 1


def test_applying_a_second_group_adds_it_instead_of_moving_the_tag(db, library_id):
    """★ 多对多（2026-10-22）：落地一条提案是**加一个归属**，不是搬走。

    一对多时代这条测试叫 `..._just_moves_it`——"放进另一个组"等于从原来那个组
    里挪出来。现在不是了，而这正是用户要多对多的理由：`mouse` 既该在「物种」
    里，也该在「模式生物」里。

    所以落地**只用 `add_tag_to_group`**（而不是 `set_tag_groups` 传全集）：
    一条提案说的是"这几个标签属于这个组"，它没资格替用户决定"它们不属于别的
    任何组"。要退出某个组走设置页那个勾选面板。
    """
    mouse = create_tag(db, library_id=library_id, name="mouse")
    old = apply_tag_groups(db, library_id=library_id, name="物种", tag_ids=[mouse.id])
    new = apply_tag_groups(db, library_id=library_id, name="模式生物", tag_ids=[mouse.id])

    assert old.id != new.id
    assert tag_group_ids(db, mouse.id) == (old.id, new.id)


def test_duplicate_tag_ids_in_a_proposal_are_collapsed(db, library_id):
    """模型偶尔会在一组里把同一个 id 写两遍。"""
    mouse = create_tag(db, library_id=library_id, name="mouse")

    group = apply_tag_groups(
        db, library_id=library_id, name="物种", tag_ids=[mouse.id, mouse.id]
    )

    assert tag_group_ids(db, list_tags(db, library_id=library_id)[0].id) == (group.id,)


def test_applying_an_empty_proposal_is_rejected(db, library_id):
    with pytest.raises(ValueError):
        apply_tag_groups(db, library_id=library_id, name="物种", tag_ids=[])


def test_applying_without_a_name_is_rejected(db, library_id):
    mouse = create_tag(db, library_id=library_id, name="mouse")

    with pytest.raises(ValueError):
        apply_tag_groups(db, library_id=library_id, name="  ", tag_ids=[mouse.id])


def test_applying_to_a_tag_from_another_library_is_rejected(db, library_id):
    """`tag_ids` 是从页面上来的。不校验的话换个 id 就能动别人库里的标签
    （和 `merge_tags` 同一条）。"""
    from domain.libraries import create_library

    other = create_library(db, owner_account_id=2, name="别人的库").id
    theirs = create_tag(db, library_id=other, name="mouse")

    with pytest.raises(ValueError):
        apply_tag_groups(db, library_id=library_id, name="物种", tag_ids=[theirs.id])


def test_a_rejected_proposal_creates_no_group(db, library_id):
    """★ 校验在建组**之前**：先建了组再发现有个 id 不属于这个库的话，会留下
    一个空组，而用户看到的是一条错误——他不会知道那个组是这么来的。"""
    from domain.libraries import create_library

    other = create_library(db, owner_account_id=2, name="别人的库").id
    mine = create_tag(db, library_id=library_id, name="mouse")
    theirs = create_tag(db, library_id=other, name="rat")

    with pytest.raises(ValueError):
        apply_tag_groups(db, library_id=library_id, name="物种", tag_ids=[mine.id, theirs.id])

    assert list_tag_groups(db, library_id=library_id) == []


def test_applying_a_group_records_no_job(db, library_id):
    """★ 刻意**不落 job**，和 `merge_tags` 正好相反。

    job 是用来事后回查的，而它值钱的前提是"这件事可能部分失败、或者慢到用户
    等不及"。建个组 + 改几个 group_id 两样都不是：瞬时、要么全成要么全不成、
    而且可逆。为它记一条 job 只是多一张要维护的表。"""
    from domain.jobs import list_jobs

    mouse = create_tag(db, library_id=library_id, name="mouse")
    before = len(list_jobs(db, account_id=1))

    apply_tag_groups(db, library_id=library_id, name="物种", tag_ids=[mouse.id])

    assert len(list_jobs(db, account_id=1)) == before


def test_a_group_created_by_hand_and_one_from_a_proposal_are_the_same_thing(db, library_id):
    """提案那条路没有自己的"AI 组"概念——建出来的就是普通分组，用户照样能
    改名、调序、删掉。"""
    mouse = create_tag(db, library_id=library_id, name="mouse")
    by_hand = create_tag_group(db, library_id=library_id, name="物种")

    from_proposal = apply_tag_groups(
        db, library_id=library_id, name="物种", tag_ids=[mouse.id]
    )

    assert from_proposal.id == by_hand.id
