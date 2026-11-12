import pytest

from domain.ai_tag_templates import (
    MAX_TEMPLATES,
    TemplateNotFound,
    TooManyTemplates,
    create_template,
    delete_template,
    effective_instruction,
    instruction_is_ai_written,
    instruction_is_stale,
    list_selected_templates,
    list_templates,
    move_template,
    update_template,
)

ACCOUNT = 1
OTHER_ACCOUNT = 2


def _tpl(db, name, instruction="按主题打标签", **kwargs):
    return create_template(db, account_id=ACCOUNT, name=name, instruction=instruction, **kwargs)


# ── 模板 ─────────────────────────────────────────────────────────────────


def test_a_new_template_goes_to_the_end(db):
    first = _tpl(db, "主题")
    second = _tpl(db, "方法")

    assert [t.id for t in list_templates(db, account_id=ACCOUNT)] == [first.id, second.id]
    assert second.sort_order > first.sort_order


def test_templates_are_per_account(db):
    _tpl(db, "我的")
    create_template(db, account_id=OTHER_ACCOUNT, name="别人的", instruction="x")

    assert [t.name for t in list_templates(db, account_id=ACCOUNT)] == ["我的"]


def test_the_same_name_twice_is_refused(db):
    _tpl(db, "主题标签")

    with pytest.raises(ValueError):
        _tpl(db, "主题标签")


def test_renaming_onto_another_name_is_refused_too(db):
    _tpl(db, "甲")
    b = _tpl(db, "乙")

    with pytest.raises(ValueError):
        update_template(db, b.id, name="甲")


def test_an_empty_name_is_refused(db):
    with pytest.raises(ValueError):
        _tpl(db, "   ")


def test_a_template_with_neither_a_description_nor_an_instruction_is_refused(db):
    with pytest.raises(ValueError):
        _tpl(db, "有名字", instruction="  ")


def test_a_description_alone_is_enough_and_doubles_as_the_instruction(db):
    tpl = create_template(db, account_id=ACCOUNT, name="只有描述", description="按研究方法打标签")

    assert tpl.instruction == ""
    assert effective_instruction(tpl) == "按研究方法打标签"


def test_a_compiled_instruction_wins_over_the_description(db):
    tpl = create_template(
        db, account_id=ACCOUNT, name="两个都有", description="人话", instruction="给模型的要求"
    )

    assert effective_instruction(tpl) == "给模型的要求"


def test_clearing_the_instruction_is_fine_as_long_as_the_description_stays(db):
    tpl = create_template(db, account_id=ACCOUNT, name="t", description="人话", instruction="要求")

    cleared = update_template(db, tpl.id, instruction="")

    assert cleared.instruction == ""
    assert effective_instruction(cleared) == "人话"

    with pytest.raises(ValueError):
        update_template(db, tpl.id, description="")


def test_only_the_selected_templates_count_as_this_round(db):
    _tpl(db, "要的")
    _tpl(db, "不要的", enabled=False)

    assert [t.name for t in list_selected_templates(db, account_id=ACCOUNT)] == ["要的"]


def test_the_template_count_has_a_ceiling(db):
    for i in range(MAX_TEMPLATES):
        _tpl(db, f"第{i}个")

    with pytest.raises(TooManyTemplates):
        _tpl(db, "再来一个")


def test_a_missing_template_is_a_not_found(db):
    with pytest.raises(TemplateNotFound):
        update_template(db, 99999, name="x")


def test_the_order_is_stable_when_sort_orders_collide(db):
    a = _tpl(db, "甲", sort_order=5)
    b = _tpl(db, "乙", sort_order=5)
    c = _tpl(db, "丙", sort_order=5)

    for _ in range(3):
        assert [t.id for t in list_templates(db, account_id=ACCOUNT)] == [a.id, b.id, c.id]


def test_deleting_a_template_just_deletes_it(db):
    """没有小节要处理——跟 `domain.ai_reviews` 不一样，这里删了就是删了。"""
    template = _tpl(db, "主题")

    delete_template(db, template.id)

    assert list_templates(db, account_id=ACCOUNT) == []
    with pytest.raises(TemplateNotFound):
        update_template(db, template.id, name="x")


# ── 调顺序 ───────────────────────────────────────────────────────────────


def _names(db):
    return [t.name for t in list_templates(db, account_id=ACCOUNT)]


def test_moving_a_template_up_and_down_changes_the_order(db):
    _tpl(db, "一")
    middle = _tpl(db, "二")
    _tpl(db, "三")

    move_template(db, middle.id, direction="up")
    assert _names(db) == ["二", "一", "三"]

    move_template(db, middle.id, direction="down")
    assert _names(db) == ["一", "二", "三"]


def test_moving_past_the_end_does_nothing_and_does_not_raise(db):
    first = _tpl(db, "一")
    last = _tpl(db, "二")

    move_template(db, first.id, direction="up")
    move_template(db, last.id, direction="down")

    assert _names(db) == ["一", "二"]


def test_moving_renumbers_the_whole_list_so_ties_cannot_block_it(db):
    first = _tpl(db, "一")
    second = _tpl(db, "二")
    update_template(db, first.id, sort_order=5)
    update_template(db, second.id, sort_order=5)

    move_template(db, second.id, direction="up")

    assert _names(db) == ["二", "一"]


def test_moving_only_touches_this_account(db):
    mine = _tpl(db, "我的")
    create_template(db, account_id=OTHER_ACCOUNT, name="别人的", instruction="x")

    moved = move_template(db, mine.id, direction="up")

    assert [t.name for t in moved] == ["我的"]


def test_an_unknown_direction_is_rejected(db):
    template = _tpl(db, "一")

    with pytest.raises(ValueError):
        move_template(db, template.id, direction="sideways")


# ── 这段要求是谁写的 ─────────────────────────────────────────────────────


def test_a_hand_written_instruction_does_not_claim_to_be_ai_written(db):
    template = _tpl(db, "手写", instruction="我自己写的要求")

    assert instruction_is_ai_written(template) is False
    assert instruction_is_stale(template) is False


def test_a_generated_instruction_says_so_until_the_description_changes(db):
    template = create_template(
        db, account_id=ACCOUNT, name="生成的", description="按研究方法打标签",
        instruction="AI 写的要求", instruction_from_description="按研究方法打标签",
    )
    assert instruction_is_ai_written(template) is True
    assert instruction_is_stale(template) is False

    changed = update_template(db, template.id, description="按研究对象打标签")
    assert instruction_is_ai_written(changed) is True
    assert instruction_is_stale(changed) is True

    fresh = update_template(
        db, changed.id, instruction="新的要求",
        instruction_from_description="按研究对象打标签",
    )
    assert instruction_is_stale(fresh) is False


def test_hand_editing_the_instruction_drops_the_ai_claim(db):
    template = create_template(
        db, account_id=ACCOUNT, name="生成的", description="人话",
        instruction="AI 写的", instruction_from_description="人话",
    )

    edited = update_template(
        db, template.id, instruction="我手改过了", instruction_from_description="",
    )

    assert instruction_is_ai_written(edited) is False


def test_clearing_the_instruction_also_clears_where_it_came_from(db):
    template = create_template(
        db, account_id=ACCOUNT, name="生成的", description="人话",
        instruction="AI 写的", instruction_from_description="人话",
    )

    cleared = update_template(db, template.id, instruction="")

    assert cleared.instruction_from_description == ""
    assert instruction_is_ai_written(cleared) is False


def test_toggling_enabled_does_not_touch_where_the_instruction_came_from(db):
    template = create_template(
        db, account_id=ACCOUNT, name="生成的", description="人话",
        instruction="AI 写的", instruction_from_description="人话",
    )

    toggled = update_template(db, template.id, enabled=False)

    assert instruction_is_ai_written(toggled) is True
