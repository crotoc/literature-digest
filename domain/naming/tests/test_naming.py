"""domain/naming：附件命名模板的 CRUD + "哪条生效"。"""

import pytest

from domain.naming import (
    NamingTemplateNotFound,
    active_naming_template,
    clear_active_naming_template,
    create_naming_template,
    delete_naming_template,
    get_naming_template,
    list_naming_templates,
    set_active_naming_template,
    update_naming_template,
)

ACCOUNT = 1
OTHER = 2


def _make(db, name, pattern="[firstauthor]_[year]", *, account_id=ACCOUNT, is_active=False):
    return create_naming_template(
        db, account_id=account_id, name=name, pattern=pattern, is_active=is_active
    )


def test_a_new_account_has_no_template_and_nothing_active(db):
    """★ 一条都没有是**正常状态**，不是异常：这个功能的默认就是不改名。"""
    assert list_naming_templates(db, account_id=ACCOUNT) == []
    assert active_naming_template(db, account_id=ACCOUNT) is None


def test_create_then_list_in_insertion_order(db):
    first = _make(db, "按作者年份")
    second = _make(db, "按期刊", "[journal]_[year]")
    rows = list_naming_templates(db, account_id=ACCOUNT)
    assert [row.id for row in rows] == [first.id, second.id]
    assert [row.name for row in rows] == ["按作者年份", "按期刊"]


def test_name_and_pattern_are_trimmed_and_cannot_be_blank(db):
    row = _make(db, "  按作者年份  ", "  [year]  ")
    assert row.name == "按作者年份"
    assert row.pattern == "[year]"
    with pytest.raises(ValueError, match="模板名不能为空"):
        _make(db, "   ")
    with pytest.raises(ValueError, match="命名模板不能为空"):
        _make(db, "空的", "   ")


def test_the_same_name_twice_is_rejected(db):
    _make(db, "按作者年份")
    with pytest.raises(ValueError, match="已经有一条叫"):
        _make(db, "按作者年份", "[title]")
    # 换个账号就不算撞名
    _make(db, "按作者年份", account_id=OTHER)


def test_renaming_onto_another_name_is_rejected_but_keeping_its_own_is_fine(db):
    first = _make(db, "甲")
    _make(db, "乙")
    with pytest.raises(ValueError, match="已经有一条叫"):
        update_naming_template(db, first.id, name="乙")
    # 改成自己原来的名字不该被自己挡住
    assert update_naming_template(db, first.id, name="甲").name == "甲"


def test_update_only_touches_what_it_is_given(db):
    """★ 部分更新：只改名字不该把 pattern 冲掉，反过来也一样。"""
    row = _make(db, "甲", "[year]")
    assert update_naming_template(db, row.id, name="甲改").pattern == "[year]"
    assert update_naming_template(db, row.id, pattern="[title]").name == "甲改"


def test_update_cannot_change_which_one_is_active(db):
    """★ `is_active` 不在部分更新里——改个名字就悄悄换掉生效那条是最糟的那种
    副作用（§38.3 踩过）。"""
    first = _make(db, "甲", is_active=True)
    second = _make(db, "乙")
    update_naming_template(db, second.id, name="乙改", pattern="[title]")
    assert active_naming_template(db, account_id=ACCOUNT).id == first.id


def test_only_one_can_be_active_at_a_time(db):
    first = _make(db, "甲", is_active=True)
    second = _make(db, "乙")
    assert active_naming_template(db, account_id=ACCOUNT).id == first.id

    set_active_naming_template(db, second.id)
    assert active_naming_template(db, account_id=ACCOUNT).id == second.id
    assert [row.is_active for row in list_naming_templates(db, account_id=ACCOUNT)] == [False, True]


def test_creating_an_active_one_demotes_the_previous_active(db):
    first = _make(db, "甲", is_active=True)
    second = _make(db, "乙", is_active=True)
    assert active_naming_template(db, account_id=ACCOUNT).id == second.id
    assert get_naming_template(db, first.id).is_active is False


def test_setting_the_already_active_one_again_changes_nothing(db):
    """★ 传目标值而不是"翻一下"（§39.G2）：同一个请求重放多少次都一样。"""
    row = _make(db, "甲", is_active=True)
    set_active_naming_template(db, row.id)
    set_active_naming_template(db, row.id)
    assert active_naming_template(db, account_id=ACCOUNT).id == row.id


def test_clearing_the_active_one_means_keep_the_original_filename(db):
    row = _make(db, "甲", is_active=True)
    assert clear_active_naming_template(db, account_id=ACCOUNT) is True
    assert active_naming_template(db, account_id=ACCOUNT) is None
    assert get_naming_template(db, row.id).is_active is False
    # 本来就没有生效的那条时，照实回 False（而不是报错）
    assert clear_active_naming_template(db, account_id=ACCOUNT) is False


def test_active_is_per_account(db):
    mine = _make(db, "甲", is_active=True)
    theirs = _make(db, "甲", account_id=OTHER, is_active=True)
    assert active_naming_template(db, account_id=ACCOUNT).id == mine.id
    assert active_naming_template(db, account_id=OTHER).id == theirs.id


def test_deleting_the_active_one_leaves_nothing_active(db):
    """★ 不自动把别的某一条顶上来——退到"随便另一条"去给文件改名没人想要。"""
    first = _make(db, "甲", is_active=True)
    _make(db, "乙")
    assert delete_naming_template(db, first.id) == "甲"
    assert active_naming_template(db, account_id=ACCOUNT) is None
    assert len(list_naming_templates(db, account_id=ACCOUNT)) == 1


def test_unknown_id_raises(db):
    for call in (
        lambda: get_naming_template(db, 9999),
        lambda: update_naming_template(db, 9999, name="x"),
        lambda: set_active_naming_template(db, 9999),
        lambda: delete_naming_template(db, 9999),
    ):
        with pytest.raises(NamingTemplateNotFound):
            call()
