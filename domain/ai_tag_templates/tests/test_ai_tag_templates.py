import pytest

from domain.ai_tag_templates import (
    MAX_TEMPLATES,
    TooManyTemplates,
    create_template,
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


def test_templates_are_per_account(db):
    _tpl(db, "我的")
    create_template(db, account_id=OTHER_ACCOUNT, name="别人的", instruction="x")

    assert [t.name for t in list_templates(db, account_id=ACCOUNT)] == ["我的"]


def test_the_same_name_twice_is_refused(db):
    _tpl(db, "主题标签")

    with pytest.raises(ValueError):
        _tpl(db, "主题标签")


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


# ── 调顺序 ───────────────────────────────────────────────────────────────


def _names(db):
    return [t.name for t in list_templates(db, account_id=ACCOUNT)]


def test_moving_renumbers_the_whole_list_so_ties_cannot_block_it(db):
    first = _tpl(db, "一")
    second = _tpl(db, "二")
    update_template(db, first.id, sort_order=5)
    update_template(db, second.id, sort_order=5)

    move_template(db, second.id, direction="up")

    assert _names(db) == ["二", "一"]


# ── 这段要求是谁写的 ─────────────────────────────────────────────────────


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
