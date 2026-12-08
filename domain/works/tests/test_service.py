import pytest

from caps.bibformats import Person
from domain.works.service import (
    IdentifierBelongsToDeletedWork,
    IdentifierConflict,
    WorkNotFound,
    add_identifier,
    add_relation,
    count_works,
    create_work,
    duplicate_work,
    find_by_identifier,
    get_work,
    list_duplicate_candidates,
    list_identifiers,
    list_provenance,
    list_relations,
    list_work_ids_incomplete,
    list_work_ids_starred,
    list_works,
    metadata_field_count,
    purge_work,
    record_duplicate_candidate,
    record_provenance,
    resolve_duplicate_candidate,
    restore_work,
    set_work_starred,
    soft_delete_work,
    update_work,
)

LIBRARY = 1
OTHER_LIBRARY = 2


def _make_work(db, *, library_id=LIBRARY, title="Deep Learning for Genomics", year=2020, **kwargs):
    return create_work(db, library_id=library_id, title=title, year=year, **kwargs)


# ── create_work / get_work ───────────────────────────────────────────────


def test_create_work_with_authors_round_trips(db):
    authors = (Person(family="Doe", given="Jane"), Person(literal="World Health Organization"))
    work = create_work(db, library_id=LIBRARY, title="X", year=2020, authors=authors)
    fetched = get_work(db, work.id)
    assert fetched.authors == authors


def test_get_work_hides_deleted_by_default(db):
    work = _make_work(db)
    soft_delete_work(db, work.id)
    with pytest.raises(WorkNotFound):
        get_work(db, work.id)
    assert get_work(db, work.id, include_deleted=True).id == work.id


# ── update_work ──────────────────────────────────────────────────────────


def test_update_work_only_touches_passed_fields(db):
    work = _make_work(db, abstract="original abstract")
    updated = update_work(db, work.id, title="New Title")
    assert updated.title == "New Title"
    assert updated.abstract == "original abstract"


def test_update_work_recomputes_title_year_key_on_title_change(db):
    work = _make_work(db, title="Old Title", year=2020)
    old_key = work.title_year_key
    updated = update_work(db, work.id, title="Brand New Title")
    assert updated.title_year_key != old_key
    assert updated.title_year_key.endswith("_2020")


# ── soft delete / restore / purge ───────────────────────────────────────


def test_soft_delete_is_idempotent(db):
    work = _make_work(db)
    soft_delete_work(db, work.id)
    first_deleted_at = get_work(db, work.id, include_deleted=True).deleted_at
    soft_delete_work(db, work.id)
    second_deleted_at = get_work(db, work.id, include_deleted=True).deleted_at
    assert first_deleted_at == second_deleted_at


def test_restore_does_not_disturb_identifiers(db):
    """软删期间挂的标识符恢复后原样还在，不需要任何额外处理。"""
    work = _make_work(db)
    add_identifier(db, library_id=LIBRARY, work_id=work.id, scheme="doi", value="10.1/abc")
    soft_delete_work(db, work.id)
    restore_work(db, work.id)
    identifiers = list_identifiers(db, work.id)
    assert len(identifiers) == 1
    assert identifiers[0].value_norm == "10.1/abc"


def test_purge_removes_work_and_its_own_domain_rows(db):
    a = _make_work(db, title="A", year=2020)
    b = _make_work(db, title="B", year=2021)
    add_identifier(db, library_id=LIBRARY, work_id=a.id, scheme="doi", value="10.1/a")
    add_relation(db, library_id=LIBRARY, from_work_id=a.id, to_work_id=b.id, relation_type="related_to")
    record_provenance(db, work_id=a.id, source="crossref")
    record_duplicate_candidate(
        db, library_id=LIBRARY, work_id=a.id, candidate_work_id=b.id, reason="same_title_year"
    )

    purge_work(db, a.id)

    with pytest.raises(WorkNotFound):
        get_work(db, a.id, include_deleted=True)
    assert list_identifiers(db, a.id) == []
    assert list_relations(db, b.id) == []
    assert list_duplicate_candidates(db, library_id=LIBRARY) == []
    # b 本身毫发无伤
    assert get_work(db, b.id).id == b.id


# ── list_works ───────────────────────────────────────────────────────────


def test_list_works_scoped_to_library(db):
    _make_work(db, library_id=LIBRARY, title="Mine")
    _make_work(db, library_id=OTHER_LIBRARY, title="Not mine")

    works = list_works(db, library_id=LIBRARY)
    assert len(works) == 1
    assert works[0].title == "Mine"


def test_list_works_work_ids_empty_list_means_no_candidates(db):
    _make_work(db, title="A")

    works = list_works(db, library_id=LIBRARY, work_ids=[])
    assert works == []


def test_list_works_deleted_only_returns_just_trashed(db):
    kept = _make_work(db, title="Kept")
    gone = _make_work(db, title="Gone")
    soft_delete_work(db, gone.id)

    works = list_works(db, library_id=LIBRARY, deleted_only=True)
    assert [w.id for w in works] == [gone.id]
    assert kept.id not in [w.id for w in works]


def test_count_works_matches_list_works_filters(db):
    a = _make_work(db, title="A")
    _make_work(db, title="B")
    gone = _make_work(db, title="Gone")
    soft_delete_work(db, gone.id)

    assert count_works(db, library_id=LIBRARY) == 2
    assert count_works(db, library_id=LIBRARY, include_deleted=True) == 3
    assert count_works(db, library_id=LIBRARY, deleted_only=True) == 1
    assert count_works(db, library_id=LIBRARY, work_ids=[a.id]) == 1
    assert count_works(db, library_id=LIBRARY, work_ids=[]) == 0


# ── 标识符 ────────────────────────────────────────────────────────────────


def test_add_identifier_normalizes_doi_prefix(db):
    work = _make_work(db)
    add_identifier(db, library_id=LIBRARY, work_id=work.id, scheme="doi", value="https://doi.org/10.1/abc")

    found = find_by_identifier(db, library_id=LIBRARY, scheme="doi", value="10.1/abc")
    assert found.id == work.id


def test_add_identifier_conflicts_with_another_non_deleted_work(db):
    a = _make_work(db, title="A")
    b = _make_work(db, title="B")
    add_identifier(db, library_id=LIBRARY, work_id=a.id, scheme="doi", value="10.1/abc")

    with pytest.raises(IdentifierConflict) as exc_info:
        add_identifier(db, library_id=LIBRARY, work_id=b.id, scheme="doi", value="10.1/abc")
    assert exc_info.value.existing_work_id == a.id


def test_add_identifier_signals_deleted_work_instead_of_conflict(db):
    a = _make_work(db, title="A")
    b = _make_work(db, title="B")
    add_identifier(db, library_id=LIBRARY, work_id=a.id, scheme="doi", value="10.1/abc")
    soft_delete_work(db, a.id)

    with pytest.raises(IdentifierBelongsToDeletedWork) as exc_info:
        add_identifier(db, library_id=LIBRARY, work_id=b.id, scheme="doi", value="10.1/abc")
    assert exc_info.value.deleted_work_id == a.id


def test_add_identifier_scoped_to_library(db):
    a = _make_work(db, library_id=LIBRARY, title="A")
    b = _make_work(db, library_id=OTHER_LIBRARY, title="B")
    add_identifier(db, library_id=LIBRARY, work_id=a.id, scheme="doi", value="10.1/abc")

    # 不同库，同一个 DOI 字面值不冲突
    identifier = add_identifier(db, library_id=OTHER_LIBRARY, work_id=b.id, scheme="doi", value="10.1/abc")
    assert identifier.work_id == b.id


def test_find_by_identifier_hides_deleted_work_by_default(db):
    work = _make_work(db)
    add_identifier(db, library_id=LIBRARY, work_id=work.id, scheme="doi", value="10.1/abc")
    soft_delete_work(db, work.id)

    assert find_by_identifier(db, library_id=LIBRARY, scheme="doi", value="10.1/abc") is None
    found = find_by_identifier(db, library_id=LIBRARY, scheme="doi", value="10.1/abc", include_deleted=True)
    assert found.id == work.id


# ── 疑似重复候选 ──────────────────────────────────────────────────────────


def test_record_duplicate_candidate_is_idempotent_per_pair(db):
    a = _make_work(db, title="A", year=2020)
    b = _make_work(db, title="a", year=2020)

    first = record_duplicate_candidate(
        db, library_id=LIBRARY, work_id=a.id, candidate_work_id=b.id, reason="same_title_year"
    )
    second = record_duplicate_candidate(
        db, library_id=LIBRARY, work_id=a.id, candidate_work_id=b.id, reason="same_title_year"
    )
    assert first.id == second.id
    assert len(list_duplicate_candidates(db, library_id=LIBRARY)) == 1


def test_resolve_duplicate_candidate_sets_resolved_at(db):
    a = _make_work(db, title="A", year=2020)
    b = _make_work(db, title="a", year=2020)
    candidate = record_duplicate_candidate(
        db, library_id=LIBRARY, work_id=a.id, candidate_work_id=b.id, reason="same_title_year"
    )
    resolved = resolve_duplicate_candidate(db, candidate.id, status="dismissed")
    assert resolved.status == "dismissed"
    assert resolved.resolved_at is not None


# ── 文献间关系 ─────────────────────────────────────────────────────────────


def test_add_relation_then_list_from_either_side(db):
    a = _make_work(db, title="A")
    b = _make_work(db, title="B")
    add_relation(db, library_id=LIBRARY, from_work_id=a.id, to_work_id=b.id, relation_type="preprint_of")

    assert len(list_relations(db, a.id)) == 1
    assert len(list_relations(db, b.id)) == 1


def test_add_relation_rejects_self_loop(db):
    a = _make_work(db)
    with pytest.raises(ValueError):
        add_relation(db, library_id=LIBRARY, from_work_id=a.id, to_work_id=a.id, relation_type="preprint_of")


# ── 来源溯源 ───────────────────────────────────────────────────────────────


def test_record_provenance_then_list_newest_first(db):
    work = _make_work(db)
    record_provenance(db, work_id=work.id, source="crossref", source_id="10.1/abc")
    record_provenance(db, work_id=work.id, source="pubmed", source_id="12345", payload={"raw": "x"})

    rows = list_provenance(db, work.id)
    assert [r.source for r in rows] == ["pubmed", "crossref"]
    assert rows[0].payload == {"raw": "x"}


# ── 收藏 ───────────────────────────────────────────────────────────────────


def test_starred_ids_are_scoped_to_one_library(db):
    mine = _make_work(db, library_id=LIBRARY)
    theirs = _make_work(db, library_id=LIBRARY + 1)
    set_work_starred(db, mine.id, starred=True)
    set_work_starred(db, theirs.id, starred=True)

    assert list_work_ids_starred(db, library_id=LIBRARY) == {mine.id}


# ── 复制一份 ───────────────────────────────────────────────────────────────


def test_duplicate_copies_the_scalar_fields(db):
    original = _make_work(
        db, title="Original", year=2020, authors=[Person(family="Lee", given="Ann")],
        container_title="Nature", volume="7", issue="2", pages="1-9", abstract="abs",
    )

    copy = duplicate_work(db, original.id)

    assert copy.id != original.id
    for field in ("title", "year", "container_title", "volume", "issue", "pages", "abstract", "item_type"):
        assert getattr(copy, field) == getattr(original, field), field
    assert copy.authors == original.authors


def test_duplicate_does_not_copy_identifiers(db):
    """同一个库里一个 DOI 只能属于一条记录（work_identifiers 上有唯一约束）。

    所以副本不带标识符——不是漏做，是复制过去必然撞约束，而且两条记录共享
    一个 DOI 本身就是矛盾的。
    """
    original = _make_work(db)
    add_identifier(db, library_id=LIBRARY, work_id=original.id, scheme="doi", value="10.1/abc")

    copy = duplicate_work(db, original.id)

    assert list_identifiers(db, copy.id) == []
    assert [i.value for i in list_identifiers(db, original.id)] == ["10.1/abc"]


# ── 按作者排序（第一作者的姓）────────────────────────────────────────────


def test_updating_authors_updates_the_sort_key(db):
    """派生列必须跟着 update_work 一起走——漏了它排序会按旧作者排，而且不报错。"""
    work = _make_work(db, title="renamed", authors=[Person(family="Zzz")])
    other = _make_work(db, title="other", authors=[Person(family="Mmm")])

    update_work(db, work.id, authors=[Person(family="Aaa")])

    titles = [w.title for w in list_works(db, library_id=LIBRARY, sort_by="author", sort_dir="asc")]
    assert titles == ["renamed", "other"], titles
    assert other.id != work.id


def test_sorting_is_stable_when_the_sort_column_ties(db):
    """主排序列撞了的时候次序按 id——不然分页会漏记录也会重复记录。

    三条都是同一个姓，两次查询（整份 vs 分两页取）必须给出同一个顺序。
    """
    for index in range(3):
        _make_work(db, title=f"same surname {index}", authors=[Person(family="Smith")])

    whole = [w.id for w in list_works(db, library_id=LIBRARY, sort_by="author", sort_dir="asc")]
    first_page = [
        w.id for w in list_works(db, library_id=LIBRARY, sort_by="author", sort_dir="asc", limit=2)
    ]
    second_page = [
        w.id
        for w in list_works(
            db, library_id=LIBRARY, sort_by="author", sort_dir="asc", limit=2, offset=2
        )
    ]

    assert first_page + second_page == whole
    assert len(set(whole)) == 3


# ── 元数据不完整（= 引用不出来）──────────────────────────────────────────


def test_incomplete_flags_the_four_things_a_citation_cannot_do_without(db):
    """标准是用户 2026-10-19 定的：缺作者 / 缺年份 / 缺标题 / 期刊论文缺期刊名。"""
    full = create_work(
        db, library_id=LIBRARY, item_type="journal_article", title="Complete",
        year=2020, container_title="Nature", authors=[Person(family="Brown")],
    )
    no_author = _make_work(db, title="No author", year=2020)
    no_year = _make_work(db, title="No year", year=None, authors=[Person(family="Brown")])
    no_title = _make_work(db, title="", year=2020, authors=[Person(family="Brown")])
    no_journal = create_work(
        db, library_id=LIBRARY, item_type="journal_article", title="No journal",
        year=2020, authors=[Person(family="Brown")],
    )

    incomplete = list_work_ids_incomplete(db, library_id=LIBRARY)

    assert full.id not in incomplete
    assert {no_author.id, no_year.id, no_title.id, no_journal.id} <= incomplete


# ── metadata_field_count ─────────────────────────────────────────────────


def test_metadata_field_count_treats_blank_and_empty_as_not_filled(db):
    """★ 空串和空作者列表算**没填**。不这样的话，一条"字段都在但全是空串"的
    记录会在 `keep=fullest` 里赢过一条真有内容的——而赢的那一刻另一篇被彻底
    删掉了。"""
    blank = _make_work(db, title="Blank bits", year=2020,
                       container_title="   ", abstract="", authors=())
    assert metadata_field_count(blank) == 2, "只有标题和年份算填了"
