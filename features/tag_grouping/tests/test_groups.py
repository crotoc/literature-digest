"""「AI 建议分组」点「确认分组」之后真正发生的事。

和 `merge_tags` 并排看才看得清这一轮的全部意思：同一个按钮形状、同一份提案
格式，但一边是建个桶把标签放进去（可逆、标签一个不动），另一边是把标签合并
掉（不可逆）。§34.1 那笔债就是这两件事曾经共用一条路由。
"""

import pytest

from domain.tags import (
    add_tag_to_work,
    create_tag,
    list_tag_groups,
    list_tags,
    list_tags_for_work,
    tag_group_ids,
)
from domain.works import create_work
from features.tag_grouping import apply_tag_groups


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
