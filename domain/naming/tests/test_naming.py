"""domain/naming：附件命名模板的 CRUD + "哪条生效"。"""

import pytest

from domain.naming import (
    active_naming_template,
    create_naming_template,
    delete_naming_template,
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


def test_the_same_name_twice_is_rejected(db):
    _make(db, "按作者年份")
    with pytest.raises(ValueError, match="已经有一条叫"):
        _make(db, "按作者年份", "[title]")
    # 换个账号就不算撞名
    _make(db, "按作者年份", account_id=OTHER)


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
