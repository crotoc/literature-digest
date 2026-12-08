import pytest

from domain.jobs import list_jobs
from domain.tags import (
    TagNotFound,
    add_tag_to_work,
    create_tag,
    list_tags,
    list_tags_for_work,
    list_work_ids_for_tag,
    list_work_ids_with_ai_tags,
    list_work_tags,
)
from domain.works import create_work
from features.tag_grouping import merge_tags

ACCOUNT = 1


def test_merge_tags_moves_works_and_deletes_source_tags(db, library_id):
    w1 = create_work(db, library_id=library_id, title="A").id
    w2 = create_work(db, library_id=library_id, title="B").id
    neuro = create_tag(db, library_id=library_id, name="neuro")
    neuroscience = create_tag(db, library_id=library_id, name="Neuroscience")

    from domain.tags import add_tag_to_work

    add_tag_to_work(db, library_id=library_id, work_id=w1, tag_id=neuro.id)
    add_tag_to_work(db, library_id=library_id, work_id=w2, tag_id=neuroscience.id)

    result = merge_tags(
        db, account_id=ACCOUNT, library_id=library_id,
        tag_ids=[neuro.id, neuroscience.id], target_name="neuroscience",
    )

    assert result.job.status == "succeeded"
    assert result.job.counts == {"tags_merged": 2, "works_retagged": 2}
    assert result.works_retagged == 2
    assert set(result.merged_tag_ids) == {neuro.id, neuroscience.id}

    remaining = {tag.name for tag in list_tags(db, library_id=library_id)}
    assert remaining == {"neuroscience"}
    assert {t.name for t in list_tags_for_work(db, w1)} == {"neuroscience"}
    assert {t.name for t in list_tags_for_work(db, w2)} == {"neuroscience"}

    with pytest.raises(TagNotFound):
        from domain.tags import get_tag

        get_tag(db, neuro.id)


def test_merge_tags_reuses_existing_tag_when_target_name_matches_one_of_the_sources(db, library_id):
    a = create_tag(db, library_id=library_id, name="A")
    b = create_tag(db, library_id=library_id, name="B")

    result = merge_tags(db, account_id=ACCOUNT, library_id=library_id, tag_ids=[a.id, b.id], target_name="A")

    assert result.target_tag.id == a.id
    assert result.merged_tag_ids == (b.id,)


def test_merge_tags_rejects_tag_from_another_library(db, library_id):
    from domain.libraries import create_library

    other_library_id = create_library(db, owner_account_id=ACCOUNT, name="另一个库").id
    a = create_tag(db, library_id=library_id, name="A")
    other = create_tag(db, library_id=other_library_id, name="other")

    with pytest.raises(ValueError):
        merge_tags(db, account_id=ACCOUNT, library_id=library_id, tag_ids=[a.id, other.id], target_name="A")


def test_merge_tags_deduplicates_tag_that_already_has_the_target_tag(db, library_id):
    """work 同时打了源标签和目标标签时，`add_tag_to_work` 的幂等性保证
    合并不会报错、也不会重复计数成两条 work_tag。"""
    w = create_work(db, library_id=library_id, title="A").id
    a = create_tag(db, library_id=library_id, name="A")
    b = create_tag(db, library_id=library_id, name="B")

    from domain.tags import add_tag_to_work

    add_tag_to_work(db, library_id=library_id, work_id=w, tag_id=a.id)
    add_tag_to_work(db, library_id=library_id, work_id=w, tag_id=b.id)

    result = merge_tags(db, account_id=ACCOUNT, library_id=library_id, tag_ids=[a.id, b.id], target_name="A")

    assert result.works_retagged == 1
    assert [t.id for t in list_tags_for_work(db, w)] == [a.id]
    assert list_work_ids_for_tag(db, a.id) == [w]


def test_merging_tags_keeps_the_ai_ones_ai(db, library_id):
    """★★ 这一条最要紧：AI「找重复」的提案点下去走的就是 `merge_tags`。

    不继承 origin 的话，"用 AI 清理 AI 贴的标签"每跑一次就把一批 AI 标签洗成
    人工的——而那正是"撤掉 AI 加的"要能找到的东西，等于这个功能自己把自己
    的数据抹掉。
    """
    by_ai = create_work(db, library_id=library_id, title="AI 贴的").id
    by_hand = create_work(db, library_id=library_id, title="手打的").id
    lower = create_tag(db, library_id=library_id, name="crispr")
    upper = create_tag(db, library_id=library_id, name="CRISPR")
    add_tag_to_work(db, library_id=library_id, work_id=by_ai, tag_id=lower.id, origin="ai")
    add_tag_to_work(db, library_id=library_id, work_id=by_hand, tag_id=upper.id)

    merge_tags(
        db, account_id=ACCOUNT, library_id=library_id,
        tag_ids=[lower.id, upper.id], target_name="CRISPR",
    )

    assert {link.origin for link in list_work_tags(db, by_ai)} == {"ai"}
    assert {link.origin for link in list_work_tags(db, by_hand)} == {"manual"}
    assert list_work_ids_with_ai_tags(db, library_id=library_id) == {by_ai}


def test_a_merge_that_blows_up_halfway_leaves_nothing_behind(db, library_id, monkeypatch):
    """设置页路由接住异常后照常返回，请求收尾会 commit——那时不能有半截合并和
    永远 `running` 的 job（2026-12-01 实测攒了 10 条）。"""
    import features.tag_grouping.service as service

    work_id = create_work(db, library_id=library_id, title="A").id
    a = create_tag(db, library_id=library_id, name="a")
    b = create_tag(db, library_id=library_id, name="b")
    add_tag_to_work(db, library_id=library_id, work_id=work_id, tag_id=a.id)
    db.commit()

    def boom(*args, **kwargs):
        raise TagNotFound("中途没了")

    monkeypatch.setattr(service, "_remove_tag_from_work", boom)
    with pytest.raises(TagNotFound):
        merge_tags(db, account_id=ACCOUNT, library_id=library_id, tag_ids=[a.id, b.id], target_name="c")
    db.commit()  # 请求依赖 `app.shell.deps.db` 收尾那一下

    assert {t.name for t in list_tags(db, library_id=library_id)} == {"a", "b"}
    assert {t.name for t in list_tags_for_work(db, work_id)} == {"a"}
    assert list_jobs(db, account_id=ACCOUNT) == []
