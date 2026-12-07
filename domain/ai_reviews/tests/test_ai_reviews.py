import pytest

from domain.ai_reviews import (
    MAX_TEMPLATES,
    SectionNotFound,
    TemplateNotFound,
    TooManyTemplates,
    create_template,
    delete_section,
    delete_template,
    detach_template_sections,
    effective_instruction,
    instruction_is_ai_written,
    instruction_is_stale,
    list_sections,
    list_selected_templates,
    list_templates,
    move_template,
    save_section_body,
    sections_for_works,
    update_template,
    upsert_section,
)

ACCOUNT = 1
OTHER_ACCOUNT = 2
LIBRARY = 7


def _tpl(db, name, instruction="写点什么", **kwargs):
    return create_template(db, account_id=ACCOUNT, name=name, instruction=instruction, **kwargs)


# ── 模板 ─────────────────────────────────────────────────────────────────


def test_a_new_template_goes_to_the_end(db):
    first = _tpl(db, "一节")
    second = _tpl(db, "二节")

    assert [t.id for t in list_templates(db, account_id=ACCOUNT)] == [first.id, second.id]
    assert second.sort_order > first.sort_order


def test_templates_are_per_account(db):
    _tpl(db, "我的")
    create_template(db, account_id=OTHER_ACCOUNT, name="别人的", instruction="x")

    assert [t.name for t in list_templates(db, account_id=ACCOUNT)] == ["我的"]


def test_the_same_name_twice_is_refused(db):
    """同名两个模板在卡片上是两个一模一样的小节标题，分不清谁是谁。"""
    _tpl(db, "一句话结论")

    with pytest.raises(ValueError):
        _tpl(db, "一句话结论")


def test_renaming_onto_another_name_is_refused_too(db):
    _tpl(db, "甲")
    b = _tpl(db, "乙")

    with pytest.raises(ValueError):
        update_template(db, b.id, name="甲")


def test_an_empty_name_is_refused(db):
    with pytest.raises(ValueError):
        _tpl(db, "   ")


def test_a_template_with_neither_a_description_nor_an_instruction_is_refused(db):
    """两个都空就没法告诉模型要写什么了。只填一个是合法的（下面两条）。"""
    with pytest.raises(ValueError):
        _tpl(db, "有名字", instruction="  ")


def test_a_description_alone_is_enough_and_doubles_as_the_instruction(db):
    """★ 只写了描述、还没让 AI 编译 —— 这必须是个能存下来、也能用的状态。

    不这么做的话"描述填好了但编译失败/还没配 AI 连接"就是个死胡同：存不下来，
    而编译要联网。所以 `effective_instruction` 在要求为空时退回用描述。
    """
    tpl = create_template(db, account_id=ACCOUNT, name="只有描述", description="我想要一段速读")

    assert tpl.instruction == ""
    assert effective_instruction(tpl) == "我想要一段速读"


def test_a_compiled_instruction_wins_over_the_description(db):
    """编译过之后用要求，不再用描述——描述只是它的来源（= intent 那条
    question_text → 编译结果的关系）。"""
    tpl = create_template(
        db, account_id=ACCOUNT, name="两个都有", description="人话", instruction="给模型的要求"
    )

    assert effective_instruction(tpl) == "给模型的要求"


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


def test_only_the_selected_templates_count_as_this_round(db):
    """"选多个"就是 enabled 这一列——没有另一个 selected。"""
    _tpl(db, "要的")
    _tpl(db, "不要的", enabled=False)

    assert [t.name for t in list_selected_templates(db, account_id=ACCOUNT)] == ["要的"]


def test_the_template_count_has_a_ceiling(db):
    """不是防滥用，是防一次请求太大：选十几节的话输出会被模型自己的长度上限
    截断，后面几节直接缺。"""
    for i in range(MAX_TEMPLATES):
        _tpl(db, f"第{i}节")

    with pytest.raises(TooManyTemplates):
        _tpl(db, "再来一个")


def test_a_missing_template_is_a_not_found(db):
    with pytest.raises(TemplateNotFound):
        update_template(db, 99999, name="x")


def test_the_order_is_stable_when_sort_orders_collide(db):
    """sort_order 几乎一定有重复（用户可以把两个填成同一个数），只按它排的话
    两次渲染出来的顺序可能不一样。"""
    a = _tpl(db, "甲", sort_order=5)
    b = _tpl(db, "乙", sort_order=5)
    c = _tpl(db, "丙", sort_order=5)

    for _ in range(3):
        assert [t.id for t in list_templates(db, account_id=ACCOUNT)] == [a.id, b.id, c.id]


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


def test_saving_the_very_same_text_still_counts_as_edited(db):
    """`edited` 的意思是"这一节由人负责了"，不是"内容和模型给的不一样"。"""
    template = _tpl(db, "一句话结论")
    section = _section(db, template, body="一模一样")

    assert save_section_body(db, section.id, body="一模一样").edited is True


def test_regenerating_hands_the_section_back_to_the_model(db):
    template = _tpl(db, "一句话结论")
    section = _section(db, template)
    save_section_body(db, section.id, body="我改的")

    again = _section(db, template, body="模型重写的")

    assert again.edited is False
    assert again.body == "模型重写的"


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


def test_a_section_can_be_deleted_on_its_own(db):
    template = _tpl(db, "一句话结论")
    section = _section(db, template)

    delete_section(db, section.id)

    assert list_sections(db, work_id=11) == []
    with pytest.raises(SectionNotFound):
        save_section_body(db, section.id, body="x")


def test_sections_for_many_works_come_back_grouped(db):
    """列表页一页几十张卡片，逐篇查就是 N+1。"""
    template = _tpl(db, "一句话结论")
    _section(db, template, work_id=11, body="十一")
    _section(db, template, work_id=12, body="十二")

    grouped = sections_for_works(db, work_ids=[11, 12, 13])

    assert set(grouped) == {11, 12}
    assert grouped[11][0].body == "十一"
    assert grouped[12][0].body == "十二"


def test_asking_for_no_works_does_not_hit_the_database(db):
    assert sections_for_works(db, work_ids=[]) == {}


def test_sections_keep_the_order_they_were_generated_in(db):
    """顺序用的是生成那一刻的快照——模板后来调序不会让已有的小节跳位置。"""
    first = _tpl(db, "一节")
    second = _tpl(db, "二节")
    _section(db, first)
    _section(db, second)

    update_template(db, first.id, sort_order=99)   # 把第一个模板挪到最后

    assert [s.heading for s in list_sections(db, work_id=11)] == ["一节", "二节"]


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
    """幂等：多点一下没坏处，为"你已经在最上面了"报个错只是噪音。"""
    first = _tpl(db, "一")
    last = _tpl(db, "二")

    move_template(db, first.id, direction="up")
    move_template(db, last.id, direction="down")

    assert _names(db) == ["一", "二"]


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
    """★ 光看"要求非空"是判不出是谁写的——手写的也非空。

    所以存的是**当初那句描述**（空 = 没声称是 AI 写的），不是一个"要求有没有"
    的推断。
    """
    template = _tpl(db, "手写", instruction="我自己写的要求")

    assert instruction_is_ai_written(template) is False
    assert instruction_is_stale(template) is False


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


def test_hand_editing_the_instruction_drops_the_ai_claim(db):
    """页面上 `oninput` 会把那个隐藏字段清空，这里钉住 domain 照它存。"""
    template = create_template(
        db, account_id=ACCOUNT, name="生成的", description="人话",
        instruction="AI 写的", instruction_from_description="人话",
    )

    edited = update_template(
        db, template.id, instruction="我手改过了", instruction_from_description="",
    )

    assert instruction_is_ai_written(edited) is False


def test_clearing_the_instruction_also_clears_where_it_came_from(db):
    """★ 不归一化就会留下"没有要求、却记着是 AI 生成的"这种自相矛盾的行。"""
    template = create_template(
        db, account_id=ACCOUNT, name="生成的", description="人话",
        instruction="AI 写的", instruction_from_description="人话",
    )

    cleared = update_template(db, template.id, instruction="")

    assert cleared.instruction_from_description == ""
    assert instruction_is_ai_written(cleared) is False


def test_toggling_enabled_does_not_touch_where_the_instruction_came_from(db):
    """启停那条路只传 `enabled`，不该把来源抹掉。"""
    template = create_template(
        db, account_id=ACCOUNT, name="生成的", description="人话",
        instruction="AI 写的", instruction_from_description="人话",
    )

    toggled = update_template(db, template.id, enabled=False)

    assert instruction_is_ai_written(toggled) is True
