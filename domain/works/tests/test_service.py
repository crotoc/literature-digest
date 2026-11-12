import pytest

from caps.bibformats import Person
from domain.works.service import (
    DuplicateCandidateNotFound,
    IdentifierBelongsToDeletedWork,
    IdentifierConflict,
    IdentifierNotFound,
    RelationNotFound,
    WorkNotFound,
    add_identifier,
    add_relation,
    count_works,
    create_work,
    duplicate_work,
    find_by_identifier,
    find_candidates_by_title_year_key,
    get_work,
    list_duplicate_candidates,
    list_identifiers,
    list_provenance,
    list_relations,
    list_work_ids,
    list_work_ids_incomplete,
    list_work_ids_starred,
    list_works,
    metadata_field_count,
    purge_work,
    record_duplicate_candidate,
    record_provenance,
    remove_identifier,
    remove_relation,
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


def test_create_work_computes_title_year_key(db):
    work = _make_work(db)
    assert work.title_year_key is not None
    assert work.title_year_key.endswith("_2020")


def test_create_work_with_authors_round_trips(db):
    authors = (Person(family="Doe", given="Jane"), Person(literal="World Health Organization"))
    work = create_work(db, library_id=LIBRARY, title="X", year=2020, authors=authors)
    fetched = get_work(db, work.id)
    assert fetched.authors == authors


def test_create_work_rejects_bad_item_type(db):
    with pytest.raises(ValueError):
        create_work(db, library_id=LIBRARY, item_type="not_a_real_type", title="X")


def test_create_work_without_title_or_year_has_no_fingerprint(db):
    work = create_work(db, library_id=LIBRARY, note="just a stub")
    assert work.title_year_key is None


def test_get_work_missing_raises(db):
    with pytest.raises(WorkNotFound):
        get_work(db, 999)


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


def test_update_work_can_explicitly_clear_a_field(db):
    work = _make_work(db, abstract="has an abstract")
    updated = update_work(db, work.id, abstract=None)
    assert updated.abstract is None


def test_update_work_recomputes_title_year_key_on_title_change(db):
    work = _make_work(db, title="Old Title", year=2020)
    old_key = work.title_year_key
    updated = update_work(db, work.id, title="Brand New Title")
    assert updated.title_year_key != old_key
    assert updated.title_year_key.endswith("_2020")


def test_update_work_recomputes_title_year_key_on_year_change(db):
    work = _make_work(db, title="Same Title", year=2020)
    updated = update_work(db, work.id, year=2021)
    assert updated.title_year_key.endswith("_2021")


def test_update_work_leaves_title_year_key_untouched_when_neither_changes(db):
    work = _make_work(db)
    updated = update_work(db, work.id, abstract="unrelated change")
    assert updated.title_year_key == work.title_year_key


def test_update_work_missing_raises(db):
    with pytest.raises(WorkNotFound):
        update_work(db, 999, title="X")


def test_update_work_rejects_bad_item_type(db):
    work = _make_work(db)
    with pytest.raises(ValueError):
        update_work(db, work.id, item_type="bogus")


# ── soft delete / restore / purge ───────────────────────────────────────


def test_soft_delete_is_idempotent(db):
    work = _make_work(db)
    soft_delete_work(db, work.id)
    first_deleted_at = get_work(db, work.id, include_deleted=True).deleted_at
    soft_delete_work(db, work.id)
    second_deleted_at = get_work(db, work.id, include_deleted=True).deleted_at
    assert first_deleted_at == second_deleted_at


def test_soft_delete_missing_raises(db):
    with pytest.raises(WorkNotFound):
        soft_delete_work(db, 999)


def test_restore_clears_deleted_at(db):
    work = _make_work(db)
    soft_delete_work(db, work.id)
    restored = restore_work(db, work.id)
    assert restored.deleted_at is None


def test_restore_missing_raises(db):
    with pytest.raises(WorkNotFound):
        restore_work(db, 999)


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


def test_purge_missing_work_is_a_noop(db):
    """purge 一个不存在的 id 不报错——它本质是"确保它不存在"，已经满足了。"""
    purge_work(db, 999)


# ── list_works ───────────────────────────────────────────────────────────


def test_list_works_excludes_deleted_by_default(db):
    kept = _make_work(db, title="Kept")
    gone = _make_work(db, title="Gone")
    soft_delete_work(db, gone.id)

    works = list_works(db, library_id=LIBRARY)
    assert [w.id for w in works] == [kept.id]


def test_list_works_include_deleted_shows_both(db):
    kept = _make_work(db, title="Kept")
    gone = _make_work(db, title="Gone")
    soft_delete_work(db, gone.id)

    works = list_works(db, library_id=LIBRARY, include_deleted=True)
    assert {w.id for w in works} == {kept.id, gone.id}


def test_list_works_scoped_to_library(db):
    _make_work(db, library_id=LIBRARY, title="Mine")
    _make_work(db, library_id=OTHER_LIBRARY, title="Not mine")

    works = list_works(db, library_id=LIBRARY)
    assert len(works) == 1
    assert works[0].title == "Mine"


def test_list_works_orders_by_updated_at_desc(db):
    first = _make_work(db, title="First")
    second = _make_work(db, title="Second")
    update_work(db, first.id, note="bump updated_at")

    works = list_works(db, library_id=LIBRARY)
    assert [w.id for w in works] == [first.id, second.id]


def test_list_works_limit_and_offset(db):
    for i in range(5):
        _make_work(db, title=f"Work {i}", year=2000 + i)

    page = list_works(db, library_id=LIBRARY, limit=2, offset=1)
    assert len(page) == 2


def test_list_works_work_ids_filters_to_explicit_set(db):
    a = _make_work(db, title="A")
    _make_work(db, title="B")
    c = _make_work(db, title="C")

    works = list_works(db, library_id=LIBRARY, work_ids=[a.id, c.id])
    assert {w.id for w in works} == {a.id, c.id}


def test_list_works_work_ids_empty_list_means_no_candidates(db):
    _make_work(db, title="A")

    works = list_works(db, library_id=LIBRARY, work_ids=[])
    assert works == []


def test_list_works_sort_by_title_asc(db):
    _make_work(db, title="Zebra")
    _make_work(db, title="Apple")

    works = list_works(db, library_id=LIBRARY, sort_by="title", sort_dir="asc")
    assert [w.title for w in works] == ["Apple", "Zebra"]


def test_list_works_sort_by_year_desc(db):
    _make_work(db, title="Older", year=2010)
    _make_work(db, title="Newer", year=2022)

    works = list_works(db, library_id=LIBRARY, sort_by="year", sort_dir="desc")
    assert [w.title for w in works] == ["Newer", "Older"]


def test_list_works_deleted_only_returns_just_trashed(db):
    kept = _make_work(db, title="Kept")
    gone = _make_work(db, title="Gone")
    soft_delete_work(db, gone.id)

    works = list_works(db, library_id=LIBRARY, deleted_only=True)
    assert [w.id for w in works] == [gone.id]
    assert kept.id not in [w.id for w in works]


def test_list_works_deleted_only_overrides_include_deleted(db):
    _make_work(db, title="Kept")
    gone = _make_work(db, title="Gone")
    soft_delete_work(db, gone.id)

    # deleted_only=True 时 include_deleted 的默认值不该让回收站视图漏看任何东西，
    # 也不该被它意外放宽成"全都要"。
    works = list_works(db, library_id=LIBRARY, include_deleted=False, deleted_only=True)
    assert [w.id for w in works] == [gone.id]


def test_list_works_rejects_unknown_sort_by(db):
    with pytest.raises(ValueError, match="sort_by"):
        list_works(db, library_id=LIBRARY, sort_by="first_author")


def test_list_works_rejects_unknown_sort_dir(db):
    with pytest.raises(ValueError, match="sort_dir"):
        list_works(db, library_id=LIBRARY, sort_dir="sideways")


def test_list_work_ids_scoped_and_excludes_deleted_by_default(db):
    kept = _make_work(db, library_id=LIBRARY, title="Kept")
    gone = _make_work(db, library_id=LIBRARY, title="Gone")
    soft_delete_work(db, gone.id)
    _make_work(db, library_id=OTHER_LIBRARY, title="Not mine")

    assert list_work_ids(db, library_id=LIBRARY) == [kept.id]


def test_list_work_ids_honors_work_ids_filter(db):
    a = _make_work(db, title="A")
    b = _make_work(db, title="B")

    assert set(list_work_ids(db, library_id=LIBRARY, work_ids=[a.id])) == {a.id}
    assert set(list_work_ids(db, library_id=LIBRARY, work_ids=[a.id, b.id])) == {a.id, b.id}


def test_list_work_ids_deleted_only(db):
    kept = _make_work(db, title="Kept")
    gone = _make_work(db, title="Gone")
    soft_delete_work(db, gone.id)

    assert list_work_ids(db, library_id=LIBRARY, deleted_only=True) == [gone.id]
    assert kept.id not in list_work_ids(db, library_id=LIBRARY, deleted_only=True)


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


def test_add_identifier_then_find_by_identifier(db):
    work = _make_work(db)
    add_identifier(db, library_id=LIBRARY, work_id=work.id, scheme="doi", value="10.1/abc")

    found = find_by_identifier(db, library_id=LIBRARY, scheme="doi", value="10.1/ABC")
    assert found.id == work.id


def test_add_identifier_normalizes_doi_prefix(db):
    work = _make_work(db)
    add_identifier(db, library_id=LIBRARY, work_id=work.id, scheme="doi", value="https://doi.org/10.1/abc")

    found = find_by_identifier(db, library_id=LIBRARY, scheme="doi", value="10.1/abc")
    assert found.id == work.id


def test_add_identifier_is_idempotent_for_same_work(db):
    work = _make_work(db)
    first = add_identifier(db, library_id=LIBRARY, work_id=work.id, scheme="doi", value="10.1/abc")
    second = add_identifier(db, library_id=LIBRARY, work_id=work.id, scheme="doi", value="10.1/ABC")
    assert first.id == second.id
    assert len(list_identifiers(db, work.id)) == 1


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


def test_list_identifiers_empty_for_work_with_none(db):
    work = _make_work(db)
    assert list_identifiers(db, work.id) == []


def test_remove_identifier_ok(db):
    work = _make_work(db)
    identifier = add_identifier(db, library_id=LIBRARY, work_id=work.id, scheme="doi", value="10.1/abc")
    remove_identifier(db, identifier.id)
    assert list_identifiers(db, work.id) == []


def test_remove_identifier_missing_raises(db):
    with pytest.raises(IdentifierNotFound):
        remove_identifier(db, 999)


def test_find_by_identifier_missing_returns_none(db):
    assert find_by_identifier(db, library_id=LIBRARY, scheme="doi", value="nope") is None


def test_find_by_identifier_hides_deleted_work_by_default(db):
    work = _make_work(db)
    add_identifier(db, library_id=LIBRARY, work_id=work.id, scheme="doi", value="10.1/abc")
    soft_delete_work(db, work.id)

    assert find_by_identifier(db, library_id=LIBRARY, scheme="doi", value="10.1/abc") is None
    found = find_by_identifier(db, library_id=LIBRARY, scheme="doi", value="10.1/abc", include_deleted=True)
    assert found.id == work.id


# ── 疑似重复候选 ──────────────────────────────────────────────────────────


def test_find_candidates_by_title_year_key_matches_same_key(db):
    a = _make_work(db, title="Same Title", year=2020)
    b = _make_work(db, title="same title", year=2020)
    _make_work(db, title="Different", year=2020)

    candidates = find_candidates_by_title_year_key(db, library_id=LIBRARY, title_year_key=a.title_year_key)
    assert {c.id for c in candidates} == {a.id, b.id}


def test_find_candidates_excludes_given_work_id(db):
    a = _make_work(db, title="Same Title", year=2020)
    b = _make_work(db, title="same title", year=2020)

    candidates = find_candidates_by_title_year_key(
        db, library_id=LIBRARY, title_year_key=a.title_year_key, exclude_work_id=a.id
    )
    assert [c.id for c in candidates] == [b.id]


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


def test_list_duplicate_candidates_filters_by_status(db):
    a = _make_work(db, title="A", year=2020)
    b = _make_work(db, title="a", year=2020)
    candidate = record_duplicate_candidate(
        db, library_id=LIBRARY, work_id=a.id, candidate_work_id=b.id, reason="same_title_year"
    )
    resolve_duplicate_candidate(db, candidate.id, status="confirmed")

    assert len(list_duplicate_candidates(db, library_id=LIBRARY, status="confirmed")) == 1
    assert list_duplicate_candidates(db, library_id=LIBRARY, status="dismissed") == []


def test_resolve_duplicate_candidate_sets_resolved_at(db):
    a = _make_work(db, title="A", year=2020)
    b = _make_work(db, title="a", year=2020)
    candidate = record_duplicate_candidate(
        db, library_id=LIBRARY, work_id=a.id, candidate_work_id=b.id, reason="same_title_year"
    )
    resolved = resolve_duplicate_candidate(db, candidate.id, status="dismissed")
    assert resolved.status == "dismissed"
    assert resolved.resolved_at is not None


def test_resolve_duplicate_candidate_rejects_bad_status(db):
    a = _make_work(db, title="A", year=2020)
    b = _make_work(db, title="a", year=2020)
    candidate = record_duplicate_candidate(
        db, library_id=LIBRARY, work_id=a.id, candidate_work_id=b.id, reason="same_title_year"
    )
    with pytest.raises(ValueError):
        resolve_duplicate_candidate(db, candidate.id, status="pending")


def test_resolve_duplicate_candidate_missing_raises(db):
    with pytest.raises(DuplicateCandidateNotFound):
        resolve_duplicate_candidate(db, 999, status="confirmed")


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


def test_add_relation_is_idempotent_for_exact_triple(db):
    a = _make_work(db, title="A")
    b = _make_work(db, title="B")
    first = add_relation(
        db, library_id=LIBRARY, from_work_id=a.id, to_work_id=b.id, relation_type="preprint_of"
    )
    second = add_relation(
        db, library_id=LIBRARY, from_work_id=a.id, to_work_id=b.id, relation_type="preprint_of"
    )
    assert first.id == second.id
    assert len(list_relations(db, a.id)) == 1


def test_add_relation_different_type_is_a_separate_edge(db):
    a = _make_work(db, title="A")
    b = _make_work(db, title="B")
    add_relation(db, library_id=LIBRARY, from_work_id=a.id, to_work_id=b.id, relation_type="preprint_of")
    add_relation(
        db, library_id=LIBRARY, from_work_id=a.id, to_work_id=b.id, relation_type="confirmed_not_duplicate"
    )

    assert len(list_relations(db, a.id)) == 2


def test_remove_relation_ok(db):
    a = _make_work(db, title="A")
    b = _make_work(db, title="B")
    relation = add_relation(
        db, library_id=LIBRARY, from_work_id=a.id, to_work_id=b.id, relation_type="preprint_of"
    )
    remove_relation(db, relation.id)
    assert list_relations(db, a.id) == []


def test_remove_relation_missing_raises(db):
    with pytest.raises(RelationNotFound):
        remove_relation(db, 999)


# ── 来源溯源 ───────────────────────────────────────────────────────────────


def test_record_provenance_then_list_newest_first(db):
    work = _make_work(db)
    record_provenance(db, work_id=work.id, source="crossref", source_id="10.1/abc")
    record_provenance(db, work_id=work.id, source="pubmed", source_id="12345", payload={"raw": "x"})

    rows = list_provenance(db, work.id)
    assert [r.source for r in rows] == ["pubmed", "crossref"]
    assert rows[0].payload == {"raw": "x"}


def test_record_provenance_does_not_dedupe_repeated_pulls(db):
    """同一来源多次回抓是多条独立历史，不是一条记录——这是溯源表存在的意义。"""
    work = _make_work(db)
    record_provenance(db, work_id=work.id, source="crossref")
    record_provenance(db, work_id=work.id, source="crossref")

    assert len(list_provenance(db, work.id)) == 2


def test_list_provenance_empty_for_work_with_none(db):
    work = _make_work(db)
    assert list_provenance(db, work.id) == []


# ── 收藏 ───────────────────────────────────────────────────────────────────


def test_set_starred_then_list_starred_ids(db):
    kept = _make_work(db, title="Keep me")
    _make_work(db, title="Not starred")

    dto = set_work_starred(db, kept.id, starred=True)

    assert dto.starred is True
    assert list_work_ids_starred(db, library_id=LIBRARY) == {kept.id}


def test_set_starred_is_idempotent_not_a_toggle(db):
    """重复设成同一个值不会把它翻回去。

    页面上那颗星是从一屏可能已经过期的 HTML 上点的——如果这里是 toggle，
    两次快速点击（或者两个标签页同时点）会互相抵消，用户看到的是"点了没反应"。
    """
    work = _make_work(db)

    set_work_starred(db, work.id, starred=True)
    set_work_starred(db, work.id, starred=True)
    assert list_work_ids_starred(db, library_id=LIBRARY) == {work.id}

    set_work_starred(db, work.id, starred=False)
    set_work_starred(db, work.id, starred=False)
    assert list_work_ids_starred(db, library_id=LIBRARY) == set()


def test_new_work_is_not_starred(db):
    assert _make_work(db).starred is False


def test_starred_ids_are_scoped_to_one_library(db):
    mine = _make_work(db, library_id=LIBRARY)
    theirs = _make_work(db, library_id=LIBRARY + 1)
    set_work_starred(db, mine.id, starred=True)
    set_work_starred(db, theirs.id, starred=True)

    assert list_work_ids_starred(db, library_id=LIBRARY) == {mine.id}


def test_set_starred_rejects_unknown_work(db):
    with pytest.raises(WorkNotFound):
        set_work_starred(db, 999999, starred=True)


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


def test_duplicate_does_not_copy_starred(db):
    """收藏是"我关注这一条"，不是这条记录的属性。"""
    original = _make_work(db)
    set_work_starred(db, original.id, starred=True)

    assert duplicate_work(db, original.id).starred is False


def test_duplicate_rejects_unknown_work(db):
    with pytest.raises(WorkNotFound):
        duplicate_work(db, 999999)


# ── 按作者排序（第一作者的姓）────────────────────────────────────────────


def test_list_works_sort_by_author_uses_the_first_authors_family_name(db):
    """排的是第一作者的姓，不是整串作者、也不是第二个作者。

    三条记录的第一作者姓分别是 Zhang / aaronson / Müller，升序应该是
    aaronson → muller（去了变音符号）→ zhang。
    """
    _make_work(db, title="Z paper", authors=[Person(family="Zhang", given="Wei")])
    _make_work(db, title="A paper", authors=[Person(family="aaronson", given="S")])
    _make_work(
        db, title="M paper",
        authors=[Person(family="Müller", given="K"), Person(family="Aalto", given="A")],
    )

    titles = [w.title for w in list_works(db, library_id=LIBRARY, sort_by="author", sort_dir="asc")]

    assert titles == ["A paper", "M paper", "Z paper"]


def test_works_without_authors_sort_first_ascending(db):
    """没有作者的排序键是空串 → 升序排最前面，降序排最后。"""
    _make_work(db, title="has author", authors=[Person(family="Brown")])
    _make_work(db, title="no author")

    asc = [w.title for w in list_works(db, library_id=LIBRARY, sort_by="author", sort_dir="asc")]
    desc = [w.title for w in list_works(db, library_id=LIBRARY, sort_by="author", sort_dir="desc")]

    assert asc[0] == "no author"
    assert desc[0] == "has author"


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


def test_a_book_without_a_journal_name_is_not_incomplete(db):
    """"缺期刊名"只对期刊论文成立——书当然没有期刊名，那不是缺陷。"""
    book = create_work(
        db, library_id=LIBRARY, item_type="book", title="A Book",
        year=1999, authors=[Person(family="Knuth")],
    )

    assert book.id not in list_work_ids_incomplete(db, library_id=LIBRARY)


def test_missing_abstract_or_pages_is_not_incomplete(db):
    """刻意不算摘要和卷号/页码。

    实测把它们算进去会标出库里 100% 的文献（在线优先出版和预印本本来就没有
    卷号页码，book/thesis 本来就没有摘要）——一个标出全部的分面没有信息量。
    """
    bare = create_work(
        db, library_id=LIBRARY, item_type="journal_article", title="No abstract no pages",
        year=2020, container_title="Nature", authors=[Person(family="Brown")],
    )

    assert bare.id not in list_work_ids_incomplete(db, library_id=LIBRARY)


def test_incomplete_includes_soft_deleted_works(db):
    """回收站视图下同样要能按"不完整"筛，所以这个 getter 不过滤已软删的。"""
    work = _make_work(db, title="Deleted and incomplete", year=None)
    soft_delete_work(db, work.id)

    assert work.id in list_work_ids_incomplete(db, library_id=LIBRARY)


def test_filling_in_the_missing_fields_makes_it_complete(db):
    """补齐之后就不在"不完整"里了——这个分面筛出来的东西是可操作的。

    ★ 这条顺带钉住一个容易写错的地方：`create_work` 的 item_type 默认就是
    `journal_article`，所以光补作者还不够——期刊论文还得有期刊名，两项都缺
    就得都补上。我第一版测试只补了作者然后断言"完整了"，当场失败，而失败是
    对的。
    """
    work = _make_work(db, title="Will be fixed", year=2020)
    assert work.id in list_work_ids_incomplete(db, library_id=LIBRARY)

    update_work(db, work.id, authors=[Person(family="Fixed", given="A")])
    assert work.id in list_work_ids_incomplete(db, library_id=LIBRARY), "期刊名还缺着"

    update_work(db, work.id, container_title="Nature")

    assert work.id not in list_work_ids_incomplete(db, library_id=LIBRARY)


# ── metadata_field_count ─────────────────────────────────────────────────


def test_metadata_field_count_counts_only_what_is_filled_in(db):
    bare = _make_work(db, title="Bare", year=None)
    rich = _make_work(
        db, title="Rich", year=2020, container_title="Nature", abstract="A.",
        volume="7", pages="1-9", authors=(Person(family="Zhao", given="Qian"),),
    )
    assert metadata_field_count(bare) == 1, "只有标题"
    assert metadata_field_count(rich) == 7, "标题+年+期刊+摘要+卷+页+作者"


def test_metadata_field_count_treats_blank_and_empty_as_not_filled(db):
    """★ 空串和空作者列表算**没填**。不这样的话，一条"字段都在但全是空串"的
    记录会在 `keep=fullest` 里赢过一条真有内容的——而赢的那一刻另一篇被彻底
    删掉了。"""
    blank = _make_work(db, title="Blank bits", year=2020,
                       container_title="   ", abstract="", authors=())
    assert metadata_field_count(blank) == 2, "只有标题和年份算填了"


def test_metadata_field_count_ignores_starred_and_derived_fields(db):
    """★ `starred` 是**用户意图**，不是元数据——数进去的话"我给它点了星"会
    变成"它元数据更全"，而那是两个不同的问题。`title_year_key` 是派生的，
    `item_type` 永远有值，都不数。"""
    plain = _make_work(db, title="Same fields", year=2020)
    starred = _make_work(db, title="Same fields too", year=2020)
    set_work_starred(db, starred.id, starred=True)

    assert metadata_field_count(get_work(db, starred.id)) == metadata_field_count(plain)
    #: 两条都有 title_year_key（标题+年份齐了就会算出来），所以它要是被数进去，
    #: 上面那个相等还是成立——这条断言才是钉住它的那一句：
    assert get_work(db, starred.id).title_year_key is not None
    assert metadata_field_count(plain) == 2
