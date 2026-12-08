import pytest

from domain.ai_reviews import (
    MAX_TEMPLATES,
    TooManyTemplates,
    create_template,
    delete_template,
    detach_template_sections,
    effective_instruction,
    instruction_is_ai_written,
    instruction_is_stale,
    list_sections,
    list_templates,
    move_template,
    save_section_body,
    update_template,
    upsert_section,
)

ACCOUNT = 1
OTHER_ACCOUNT = 2
LIBRARY = 7


def _tpl(db, name, instruction="写点什么", **kwargs):
    return create_template(db, account_id=ACCOUNT, name=name, instruction=instruction, **kwargs)


# ── 模板 ─────────────────────────────────────────────────────────────────


def test_templates_are_per_account(db):
    _tpl(db, "我的")
    create_template(db, account_id=OTHER_ACCOUNT, name="别人的", instruction="x")

    assert [t.name for t in list_templates(db, account_id=ACCOUNT)] == ["我的"]


def test_the_same_name_twice_is_refused(db):
    """同名两个模板在卡片上是两个一模一样的小节标题，分不清谁是谁。"""
    _tpl(db, "一句话结论")

    with pytest.raises(ValueError):
        _tpl(db, "一句话结论")


def test_clearing_the_instruction_is_fine_as_long_as_the_description_stays(db):
    """★ 校验的是**改完之后那一对**，不是单个字段。

    只看传进来的这一个参数的话，"把要求清空、只留描述"会被单独拒掉——而那本来
    是合法的（清掉编译结果，回到用描述）。
    """
    tpl = create_template(db, account_id=ACCOUNT, name="t", description="人话", instruction="要求")

    cleared = update_template(db, tpl.id, instruction="")

    assert cleared.instruction == ""
    assert effective_instruction(cleared) == "人话"

    # 反过来：把描述也清掉就两个都空了，拒
    with pytest.raises(ValueError):
        update_template(db, tpl.id, description="")


def test_the_template_count_has_a_ceiling(db):
    """不是防滥用，是防一次请求太大：选十几节的话输出会被模型自己的长度上限
    截断，后面几节直接缺。"""
    for i in range(MAX_TEMPLATES):
        _tpl(db, f"第{i}节")

    with pytest.raises(TooManyTemplates):
        _tpl(db, "再来一个")


# ── 小节 ─────────────────────────────────────────────────────────────────


def _section(db, template, work_id=11, body="模型写的", model="m1"):
    return upsert_section(
        db, library_id=LIBRARY, work_id=work_id, template_id=template.id,
        heading=template.name, body=body, model=model, sort_order=template.sort_order,
    )


def test_regenerating_overwrites_the_same_section_instead_of_piling_up(db):
    """一篇 × 一个模板 = 当前只有一节。历史在 domain/works 的 provenance 里。"""
    template = _tpl(db, "一句话结论")
    first = _section(db, template, body="第一版")
    second = _section(db, template, body="第二版")

    assert first.id == second.id
    sections = list_sections(db, work_id=11)
    assert len(sections) == 1
    assert sections[0].body == "第二版"


def test_saving_a_section_marks_it_as_the_users(db):
    template = _tpl(db, "一句话结论")
    section = _section(db, template)

    saved = save_section_body(db, section.id, body="我自己写的")

    assert saved.body == "我自己写的"
    assert saved.edited is True
    # 既然由人负责了，就别再挂着一个模型名字
    assert saved.model is None


def test_deleting_a_template_keeps_the_sections_it_produced(db):
    """★ 那些字可能是用户自己改过的——删一个模板不该把他写的东西一起扔掉。"""
    template = _tpl(db, "一句话结论")
    section = _section(db, template)
    save_section_body(db, section.id, body="我花时间改过的")

    detach_template_sections(db, template.id)
    delete_template(db, template.id)

    sections = list_sections(db, work_id=11)
    assert len(sections) == 1
    assert sections[0].body == "我花时间改过的"
    assert sections[0].template_id is None
    assert sections[0].heading == "一句话结论"   # 标题快照还在


def test_two_orphan_sections_can_coexist_on_one_work(db):
    """唯一约束是 (work_id, template_id)，而 SQL 里多个 NULL 互不相同——正是
    要的：几个模板都删掉之后，它们留下的小节各自独立存在。"""
    a = _tpl(db, "甲")
    b = _tpl(db, "乙")
    _section(db, a)
    _section(db, b)

    detach_template_sections(db, a.id)
    delete_template(db, a.id)
    detach_template_sections(db, b.id)
    delete_template(db, b.id)

    assert len(list_sections(db, work_id=11)) == 2


# ── 调顺序 ───────────────────────────────────────────────────────────────


def _names(db):
    return [t.name for t in list_templates(db, account_id=ACCOUNT)]


def test_moving_renumbers_the_whole_list_so_ties_cannot_block_it(db):
    """★ 把 sort_order 全填成同一个数（新建默认就撞、以前还能手填），然后上移。

    和邻居"交换 sort_order"的实现在这里**什么都不会发生**——两个数相等，交换
    完还是相等，稳定次序由 id 决定，用户点了按钮却一动不动。
    """
    first = _tpl(db, "一")
    second = _tpl(db, "二")
    update_template(db, first.id, sort_order=5)
    update_template(db, second.id, sort_order=5)

    move_template(db, second.id, direction="up")

    assert _names(db) == ["二", "一"]


# ── 这段要求是谁写的 ─────────────────────────────────────────────────────


def test_a_generated_instruction_says_so_until_the_description_changes(db):
    template = create_template(
        db, account_id=ACCOUNT, name="生成的", description="我想要一段速读",
        instruction="AI 写的要求", instruction_from_description="我想要一段速读",
    )
    assert instruction_is_ai_written(template) is True
    assert instruction_is_stale(template) is False

    # 改了描述 → 这段要求过期了（用户："我有可能改描述啊"）
    changed = update_template(db, template.id, description="我其实想要方法学审稿")
    assert instruction_is_ai_written(changed) is True
    assert instruction_is_stale(changed) is True

    # 重新生成一次 → 又对上了
    fresh = update_template(
        db, changed.id, instruction="新的要求",
        instruction_from_description="我其实想要方法学审稿",
    )
    assert instruction_is_stale(fresh) is False
