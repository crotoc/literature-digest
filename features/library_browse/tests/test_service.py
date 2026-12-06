import pytest

from caps.bibformats import Person
from domain.attachments import create_attachment
from domain.folders import add_work_to_folder, create_folder
from domain.notes import set_note
from domain.tags import (
    add_tag_to_group,
    add_tag_to_work,
    create_tag,
    create_tag_group,
    set_tag_enabled,
    set_tag_group_enabled,
)
from domain.works import add_identifier, create_work, set_work_starred, soft_delete_work
from features.library_browse.service import (
    FACETS,
    SORT_KEYS,
    count_facets,
    list_library_page,
    resolve_selection,
)

LIBRARY = 1
OTHER_LIBRARY = 2


def _work(db, *, title, library_id=LIBRARY, year=2020):
    return create_work(db, library_id=library_id, title=title, year=year)


# ── list_library_page：基本列表/分页/排序 ────────────────────────────────────


def test_list_library_page_lists_scoped_to_library(db):
    _work(db, title="Mine")
    _work(db, library_id=OTHER_LIBRARY, title="Not mine")

    page = list_library_page(db, library_id=LIBRARY)
    assert page.total == 1
    assert [c.work.title for c in page.items] == ["Mine"]


def test_list_library_page_excludes_deleted_by_default(db):
    kept = _work(db, title="Kept")
    gone = _work(db, title="Gone")
    soft_delete_work(db, gone.id)

    page = list_library_page(db, library_id=LIBRARY)
    assert [c.work.id for c in page.items] == [kept.id]
    assert page.total == 1


def test_list_library_page_trash_view_shows_only_deleted(db):
    _work(db, title="Kept")
    gone = _work(db, title="Gone")
    soft_delete_work(db, gone.id)

    page = list_library_page(db, library_id=LIBRARY, view="trash")
    assert [c.work.id for c in page.items] == [gone.id]
    assert page.total == 1


def test_list_library_page_sort_by_title_asc(db):
    _work(db, title="Zebra")
    _work(db, title="Apple")

    page = list_library_page(db, library_id=LIBRARY, sort_by="title", sort_dir="asc")
    assert [c.work.title for c in page.items] == ["Apple", "Zebra"]


def test_list_library_page_pagination(db):
    for i in range(5):
        _work(db, title=f"Work {i}", year=2000 + i)

    page = list_library_page(db, library_id=LIBRARY, limit=2, offset=1)
    assert len(page.items) == 2
    assert page.total == 5  # total 是筛选总数，不是这一页的条数


def test_list_library_page_rejects_unknown_view(db):
    with pytest.raises(ValueError, match="view"):
        list_library_page(db, library_id=LIBRARY, view="archived")


def test_list_library_page_rejects_unknown_sort_by(db):
    with pytest.raises(ValueError, match="sort_by"):
        list_library_page(db, library_id=LIBRARY, sort_by="first_author")


# ── list_library_page：卡片展开（tags/folders/attachments/notes） ────────────


def test_list_library_page_expands_card_attachments(db):
    work = _work(db, title="Has note and tag")
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    add_tag_to_work(db, library_id=LIBRARY, work_id=work.id, tag_id=tag.id)
    folder = create_folder(db, library_id=LIBRARY, name="2026 reading list")
    add_work_to_folder(db, library_id=LIBRARY, work_id=work.id, folder_id=folder.id)
    set_note(db, library_id=LIBRARY, work_id=work.id, content="重要")

    page = list_library_page(db, library_id=LIBRARY)
    card = page.items[0]
    assert [t.name for t in card.tags] == ["genomics"]
    assert [f.name for f in card.folders] == ["2026 reading list"]
    assert card.note is not None and card.note.content == "重要"
    assert card.attachments == ()
    assert card.identifiers == ()


def test_list_library_page_card_note_is_none_when_absent(db):
    _work(db, title="No note")

    page = list_library_page(db, library_id=LIBRARY)
    assert page.items[0].note is None


def test_list_library_page_expands_card_identifiers(db):
    work = _work(db, title="Has a DOI")
    add_identifier(db, library_id=LIBRARY, work_id=work.id, scheme="doi", value="10.1000/xyz123")
    add_identifier(db, library_id=LIBRARY, work_id=work.id, scheme="pmid", value="12345678")

    page = list_library_page(db, library_id=LIBRARY)
    card = page.items[0]
    assert {(i.scheme, i.value) for i in card.identifiers} == {
        ("doi", "10.1000/xyz123"),
        ("pmid", "12345678"),
    }


# ── list_library_page：按标签 / 文件夹筛选 ───────────────────────────────────


def test_list_library_page_filters_by_single_tag(db):
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    tagged = _work(db, title="Tagged")
    add_tag_to_work(db, library_id=LIBRARY, work_id=tagged.id, tag_id=tag.id)
    _work(db, title="Untagged")

    page = list_library_page(db, library_id=LIBRARY, tag_ids=[tag.id])
    assert [c.work.title for c in page.items] == ["Tagged"]


def test_list_library_page_filters_by_multiple_tags_is_and(db):
    tag_a = create_tag(db, library_id=LIBRARY, name="a")
    tag_b = create_tag(db, library_id=LIBRARY, name="b")
    both = _work(db, title="Both")
    add_tag_to_work(db, library_id=LIBRARY, work_id=both.id, tag_id=tag_a.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=both.id, tag_id=tag_b.id)
    only_a = _work(db, title="OnlyA")
    add_tag_to_work(db, library_id=LIBRARY, work_id=only_a.id, tag_id=tag_a.id)

    page = list_library_page(db, library_id=LIBRARY, tag_ids=[tag_a.id, tag_b.id])
    assert [c.work.title for c in page.items] == ["Both"]


def test_list_library_page_filters_by_folder(db):
    folder = create_folder(db, library_id=LIBRARY, name="reading list")
    inside = _work(db, title="Inside")
    add_work_to_folder(db, library_id=LIBRARY, work_id=inside.id, folder_id=folder.id)
    _work(db, title="Outside")

    page = list_library_page(db, library_id=LIBRARY, folder_id=folder.id)
    assert [c.work.title for c in page.items] == ["Inside"]


def test_list_library_page_tag_and_folder_combine_as_and(db):
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    folder = create_folder(db, library_id=LIBRARY, name="reading list")
    both = _work(db, title="Both")
    add_tag_to_work(db, library_id=LIBRARY, work_id=both.id, tag_id=tag.id)
    add_work_to_folder(db, library_id=LIBRARY, work_id=both.id, folder_id=folder.id)
    tag_only = _work(db, title="TagOnly")
    add_tag_to_work(db, library_id=LIBRARY, work_id=tag_only.id, tag_id=tag.id)

    page = list_library_page(db, library_id=LIBRARY, tag_ids=[tag.id], folder_id=folder.id)
    assert [c.work.title for c in page.items] == ["Both"]


def test_list_library_page_rejects_tag_from_other_library(db):
    foreign_tag = create_tag(db, library_id=OTHER_LIBRARY, name="foreign")
    with pytest.raises(ValueError, match="tag_id"):
        list_library_page(db, library_id=LIBRARY, tag_ids=[foreign_tag.id])


def test_list_library_page_rejects_folder_from_other_library(db):
    foreign_folder = create_folder(db, library_id=OTHER_LIBRARY, name="foreign")
    with pytest.raises(ValueError, match="folder_id"):
        list_library_page(db, library_id=LIBRARY, folder_id=foreign_folder.id)


# ── resolve_selection ───────────────────────────────────────────────────────


def test_resolve_selection_explicit_mode_returns_given_ids(db):
    a = _work(db, title="A")
    b = _work(db, title="B")

    result = resolve_selection(db, library_id=LIBRARY, mode="explicit", work_ids=[a.id, b.id])
    assert set(result) == {a.id, b.id}


def test_resolve_selection_explicit_mode_drops_ids_from_other_library(db):
    mine = _work(db, title="Mine")
    foreign = _work(db, library_id=OTHER_LIBRARY, title="Foreign")

    result = resolve_selection(db, library_id=LIBRARY, mode="explicit", work_ids=[mine.id, foreign.id])
    assert result == [mine.id]


def test_resolve_selection_explicit_mode_empty_input_returns_empty(db):
    assert resolve_selection(db, library_id=LIBRARY, mode="explicit", work_ids=[]) == []


def test_resolve_selection_all_filtered_expands_to_full_candidate_set(db):
    for i in range(5):
        _work(db, title=f"Work {i}", year=2000 + i)

    result = resolve_selection(db, library_id=LIBRARY, mode="all_filtered")
    assert len(result) == 5


def test_resolve_selection_all_filtered_honors_tag_filter(db):
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    tagged = _work(db, title="Tagged")
    add_tag_to_work(db, library_id=LIBRARY, work_id=tagged.id, tag_id=tag.id)
    _work(db, title="Untagged")

    result = resolve_selection(db, library_id=LIBRARY, mode="all_filtered", tag_ids=[tag.id])
    assert result == [tagged.id]


def test_resolve_selection_all_filtered_trash_view(db):
    _work(db, title="Kept")
    gone = _work(db, title="Gone")
    soft_delete_work(db, gone.id)

    result = resolve_selection(db, library_id=LIBRARY, mode="all_filtered", view="trash")
    assert result == [gone.id]


def test_resolve_selection_rejects_unknown_mode(db):
    with pytest.raises(ValueError, match="mode"):
        resolve_selection(db, library_id=LIBRARY, mode="everything")


# ── list_library_page：query 搜索 ────────────────────────────────────────────


def test_list_library_page_filters_by_query_title_ilike(db):
    _work(db, title="Deep Learning Survey")
    _work(db, title="Shallow Networks")

    page = list_library_page(db, library_id=LIBRARY, query="deep")
    assert [c.work.title for c in page.items] == ["Deep Learning Survey"]


def test_list_library_page_query_combines_with_tag_filter_as_and(db):
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    matched = _work(db, title="Deep Learning in Genomics")
    add_tag_to_work(db, library_id=LIBRARY, work_id=matched.id, tag_id=tag.id)
    _work(db, title="Deep Learning in Vision")  # 标题也匹配但没有这个标签

    page = list_library_page(db, library_id=LIBRARY, tag_ids=[tag.id], query="deep")
    assert [c.work.title for c in page.items] == ["Deep Learning in Genomics"]


def test_resolve_selection_all_filtered_honors_query(db):
    matched = _work(db, title="Deep Learning Survey")
    _work(db, title="Shallow Networks")

    result = resolve_selection(db, library_id=LIBRARY, mode="all_filtered", query="deep")
    assert result == [matched.id]


# ── count_facets ─────────────────────────────────────────────────────────────


def test_count_facets_all_zero_when_library_empty(db):
    facets = count_facets(db, library_id=LIBRARY)
    assert facets.total == 0
    assert facets.has_pdf == 0 and facets.no_pdf == 0
    assert facets.in_folder == 0 and facets.not_in_folder == 0
    assert facets.has_label == 0 and facets.no_label == 0
    assert facets.has_notes == 0 and facets.no_notes == 0
    assert facets.by_item_type == {}


def test_count_facets_all_full_when_every_work_has_every_attribute(db):
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    folder = create_folder(db, library_id=LIBRARY, name="reading list")
    for i in range(3):
        work = _work(db, title=f"Work {i}")
        add_tag_to_work(db, library_id=LIBRARY, work_id=work.id, tag_id=tag.id)
        add_work_to_folder(db, library_id=LIBRARY, work_id=work.id, folder_id=folder.id)
        set_note(db, library_id=LIBRARY, work_id=work.id, content="note")
        create_attachment(
            db,
            library_id=LIBRARY,
            work_id=work.id,
            filename="a.pdf",
            digest=f"digest-{i}",
            size=1,
            content_type="application/pdf",
        )

    facets = count_facets(db, library_id=LIBRARY)
    assert facets.total == 3
    assert facets.has_pdf == 3 and facets.no_pdf == 0
    assert facets.in_folder == 3 and facets.not_in_folder == 0
    assert facets.has_label == 3 and facets.no_label == 0
    assert facets.has_notes == 3 and facets.no_notes == 0


def test_count_facets_mixed(db):
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    has_tag = _work(db, title="Has tag")
    add_tag_to_work(db, library_id=LIBRARY, work_id=has_tag.id, tag_id=tag.id)
    _work(db, title="No tag")

    facets = count_facets(db, library_id=LIBRARY)
    assert facets.total == 2
    assert facets.has_label == 1 and facets.no_label == 1
    assert facets.has_pdf == 0 and facets.no_pdf == 2


def test_count_facets_by_item_type(db):
    create_work(db, library_id=LIBRARY, title="Article one", year=2020, item_type="journal_article")
    create_work(db, library_id=LIBRARY, title="Article two", year=2021, item_type="journal_article")
    create_work(db, library_id=LIBRARY, title="Conf paper", year=2020, item_type="conference_paper")

    facets = count_facets(db, library_id=LIBRARY)
    assert facets.by_item_type == {"journal_article": 2, "conference_paper": 1}


def test_count_facets_respects_current_filters_not_whole_library(db):
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    tagged_with_pdf = _work(db, title="Tagged with pdf")
    add_tag_to_work(db, library_id=LIBRARY, work_id=tagged_with_pdf.id, tag_id=tag.id)
    create_attachment(
        db,
        library_id=LIBRARY,
        work_id=tagged_with_pdf.id,
        filename="a.pdf",
        digest="d1",
        size=1,
        content_type="application/pdf",
    )
    tagged_without_pdf = _work(db, title="Tagged without pdf")
    add_tag_to_work(db, library_id=LIBRARY, work_id=tagged_without_pdf.id, tag_id=tag.id)
    untagged_with_pdf = _work(db, title="Untagged with pdf")
    create_attachment(
        db,
        library_id=LIBRARY,
        work_id=untagged_with_pdf.id,
        filename="b.pdf",
        digest="d2",
        size=1,
        content_type="application/pdf",
    )

    facets = count_facets(db, library_id=LIBRARY, tag_ids=[tag.id])
    assert facets.total == 2
    assert facets.has_pdf == 1 and facets.no_pdf == 1


def test_count_facets_trash_view(db):
    kept = _work(db, title="Kept")
    gone = _work(db, title="Gone")
    soft_delete_work(db, gone.id)

    facets = count_facets(db, library_id=LIBRARY, view="trash")
    assert facets.total == 1
    _ = kept  # 仅用于对照，不进 trash 视图的计数


# ── container_title 排序 ──────────────────────────────────────────────────────


def test_list_library_page_sort_by_container_title(db):
    create_work(db, library_id=LIBRARY, title="A", year=2020, container_title="Zebra Journal")
    create_work(db, library_id=LIBRARY, title="B", year=2020, container_title="Alpha Journal")

    page = list_library_page(db, library_id=LIBRARY, sort_by="container_title", sort_dir="asc")
    assert [c.work.title for c in page.items] == ["B", "A"]


# ── 分面筛选（点一下分面行就筛，见计划 §23）──────────────────────────────────


def _pdf(db, work, digest):
    create_attachment(
        db,
        library_id=LIBRARY,
        work_id=work.id,
        filename="a.pdf",
        digest=digest,
        size=1,
        content_type="application/pdf",
    )


def test_facet_filters_to_the_works_that_have_the_thing(db):
    with_pdf = _work(db, title="Has one")
    _pdf(db, with_pdf, "d1")
    _work(db, title="Has none")

    page = list_library_page(db, library_id=LIBRARY, facet="has_pdf")
    assert (page.total, [c.work.title for c in page.items]) == (1, ["Has one"])


def test_negated_facet_subtracts_from_the_candidates_not_from_the_whole_library(db):
    """`no_pdf` 是"候选集合减去有 PDF 的"，**不是**"整库减去有 PDF 的"。

    差别在有别的筛选条件时才看得出来：按标签筛过之后，`no_pdf` 不该把标签外
    的文献捞回来。拿整库去减就会（那是实现上最容易写错的一步）。
    """
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    tagged_with_pdf = _work(db, title="Tagged with pdf")
    tagged_without = _work(db, title="Tagged without pdf")
    _work(db, title="Untagged without pdf")  # 标签外的，不该出现
    _pdf(db, tagged_with_pdf, "d1")
    for work in (tagged_with_pdf, tagged_without):
        add_tag_to_work(db, library_id=LIBRARY, work_id=work.id, tag_id=tag.id)

    page = list_library_page(db, library_id=LIBRARY, tag_ids=[tag.id], facet="no_pdf")
    assert [c.work.title for c in page.items] == ["Tagged without pdf"]


def test_negated_facet_without_any_other_filter_still_works(db):
    # 这一支走的是"候选集合要先物化出来"那条路（work_ids is None）。
    _work(db, title="No pdf here")
    with_pdf = _work(db, title="Has pdf")
    _pdf(db, with_pdf, "d1")

    page = list_library_page(db, library_id=LIBRARY, facet="no_pdf")
    assert [c.work.title for c in page.items] == ["No pdf here"]


def test_negated_facet_in_trash_view_only_sees_deleted_works(db):
    # 取反要物化候选集合，那一次查询必须带上 deleted_only——漏了的话回收站里
    # 点「No PDF」会把没删的也列出来。
    live = _work(db, title="Live")
    trashed = _work(db, title="Trashed")
    soft_delete_work(db, trashed.id)
    assert live  # 它不该出现在下面的结果里

    page = list_library_page(db, library_id=LIBRARY, view="trash", facet="no_pdf")
    assert [c.work.title for c in page.items] == ["Trashed"]


def test_item_type_facet_matches_exactly_not_by_substring(db):
    # `book` 是 `book_chapter` 的前缀——拿 ILIKE 实现的话点「book」会把章节也捞进来。
    create_work(db, library_id=LIBRARY, item_type="book", title="A book")
    create_work(db, library_id=LIBRARY, item_type="book_chapter", title="A chapter")

    page = list_library_page(db, library_id=LIBRARY, item_type="book")
    assert [c.work.title for c in page.items] == ["A book"]


def test_facet_and_item_type_are_and_not_or(db):
    article_with_pdf = create_work(db, library_id=LIBRARY, item_type="journal_article", title="Article + pdf")
    _pdf(db, article_with_pdf, "d1")
    book_with_pdf = create_work(db, library_id=LIBRARY, item_type="book", title="Book + pdf")
    _pdf(db, book_with_pdf, "d2")
    create_work(db, library_id=LIBRARY, item_type="journal_article", title="Article no pdf")

    page = list_library_page(db, library_id=LIBRARY, facet="has_pdf", item_type="journal_article")
    assert [c.work.title for c in page.items] == ["Article + pdf"]


def test_unknown_facet_is_rejected(db):
    with pytest.raises(ValueError, match="facet"):
        list_library_page(db, library_id=LIBRARY, facet="has_vibes")


def test_facet_counts_ignore_the_active_facet(db):
    """面板上的计数永远是"不含分面选择"的那一批。

    不然选中 `No PDF` 之后 `No PDF` 那一行会变成"全部"、别的行塌成零——数字
    还在但没人看得懂。每一行恒定是"点我会得到 N 篇"。
    """
    with_pdf = _work(db, title="Has pdf")
    _pdf(db, with_pdf, "d1")
    _work(db, title="No pdf")

    facets = count_facets(db, library_id=LIBRARY)
    assert (facets.total, facets.has_pdf, facets.no_pdf) == (2, 1, 1)
    # 页面在 facet=no_pdf 下也是调同一个函数（不传 facet），所以数字一样。
    assert count_facets(db, library_id=LIBRARY) == facets


def test_select_all_filtered_respects_the_active_facet(db):
    """「全选所有筛选结果（N）」里的 N 是带分面的 total，展开也必须带。

    漏传的话用户看到"全选所有筛选结果（1）"，实际对 2 篇执行了批量操作。
    """
    with_pdf = _work(db, title="Has pdf")
    _pdf(db, with_pdf, "d1")
    _work(db, title="No pdf")

    picked = resolve_selection(db, library_id=LIBRARY, mode="all_filtered", facet="has_pdf")
    assert picked == [with_pdf.id]


# ── 收藏分面 ───────────────────────────────────────────────────────────────


def test_starred_facet_filters_and_counts(db):
    """收藏是**第五组二元分面**，不是第三种 view，也不是 list_works 的新参数。

    这条同时钉住"白拿"的那部分：分面机制已经会算计数、会和别的筛选条件取交集，
    所以接上一个新的 `list_work_ids_*` 就等于把 UI 那一整套（侧栏入口、面板计数、
    「全选所有筛选结果」的作用域）全接上了。
    """
    loved = _work(db, title="Loved paper")
    _work(db, title="Plain paper")
    set_work_starred(db, loved.id, starred=True)

    assert [c.work.title for c in list_library_page(db, library_id=LIBRARY, facet="starred").items] == [
        "Loved paper"
    ]
    assert [c.work.title for c in list_library_page(db, library_id=LIBRARY, facet="not_starred").items] == [
        "Plain paper"
    ]

    counts = count_facets(db, library_id=LIBRARY)
    assert (counts.starred, counts.not_starred) == (1, 1)
    assert counts.starred + counts.not_starred == counts.total


def test_starred_facet_combines_with_a_tag_filter(db):
    """取反的那一支同样要从候选集合里减，不是从整库减。"""
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    tagged_starred = _work(db, title="Tagged starred")
    tagged_plain = _work(db, title="Tagged plain")
    outsider = _work(db, title="Untagged plain")
    set_work_starred(db, tagged_starred.id, starred=True)
    for work in (tagged_starred, tagged_plain):
        add_tag_to_work(db, library_id=LIBRARY, work_id=work.id, tag_id=tag.id)

    page = list_library_page(db, library_id=LIBRARY, tag_ids=[tag.id], facet="not_starred")
    titles = [c.work.title for c in page.items]
    assert titles == ["Tagged plain"]
    assert outsider.title not in titles


def test_starred_works_can_be_found_in_the_trash_view(db):
    """回收站里也要能按收藏筛——`list_work_ids_starred` 刻意不过滤已软删的。"""
    loved = _work(db, title="Loved then trashed")
    set_work_starred(db, loved.id, starred=True)
    soft_delete_work(db, loved.id)

    page = list_library_page(db, library_id=LIBRARY, view="trash", facet="starred")
    assert [c.work.title for c in page.items] == ["Loved then trashed"]


def test_author_is_an_accepted_sort_key(db):
    """「按作者排序」接的是 domain/works 的 first_author_sort 派生列。

    这一层只负责"认不认这个 sort_by"；姓怎么取、怎么归一化是
    caps.bibformats.first_author_sort_key 的事。
    """
    assert "author" in SORT_KEYS

    create_work(db, library_id=LIBRARY, title="Zhang paper", authors=[Person(family="Zhang")])
    create_work(db, library_id=LIBRARY, title="Aaronson paper", authors=[Person(family="Aaronson")])

    page = list_library_page(db, library_id=LIBRARY, sort_by="author", sort_dir="asc")

    assert [card.work.title for card in page.items] == ["Aaronson paper", "Zhang paper"]


def test_incomplete_is_the_sixth_binary_facet(db):
    """"元数据不完整"走的是分面机制，所以筛选和计数都白拿。"""
    create_work(db, library_id=LIBRARY, title="Has everything", year=2020,
                authors=[Person(family="Brown")], item_type="book")
    create_work(db, library_id=LIBRARY, title="Missing author", year=2020, item_type="book")

    assert {"incomplete", "complete"} <= FACETS

    page = list_library_page(db, library_id=LIBRARY, facet="incomplete")
    counts = count_facets(db, library_id=LIBRARY)

    assert [card.work.title for card in page.items] == ["Missing author"]
    assert (counts.incomplete, counts.complete) == (1, 1)
    assert counts.incomplete + counts.complete == counts.total


# ── 只看这一篇 ───────────────────────────────────────────────────────────


def test_only_work_id_narrows_the_page_to_that_one_work(db):
    first = _work(db, title="第一篇").id
    _work(db, title="第二篇")

    page = list_library_page(db, library_id=LIBRARY, only_work_id=first)

    assert page.total == 1
    assert [card.work.id for card in page.items] == [first]


def test_only_work_id_is_anded_with_the_other_filters_not_an_override(db):
    """和别的筛选条件是 AND。

    撞上了（单篇 + 一个它不满足的分面）得到 0 篇是诚实的答案；悄悄把用户已选的
    分面丢掉不是。
    """
    work_id = _work(db, title="没收藏的那篇").id

    assert list_library_page(db, library_id=LIBRARY, only_work_id=work_id, facet="not_starred").total == 1
    assert list_library_page(db, library_id=LIBRARY, only_work_id=work_id, facet="starred").total == 0


def test_only_work_id_from_another_library_yields_nothing(db):
    """不属于这个库的 id 筛出 0 篇，不是报错、更不是把别人的东西列出来。

    页面层另有一道归属校验（`_require_work_in_library` → 404），这里是第二道：
    `_restrict_to_one_work` 是和候选集合取交集，天然关死了跨库。
    """
    outsider = _work(db, library_id=OTHER_LIBRARY, title="别人的").id

    assert list_library_page(db, library_id=LIBRARY, only_work_id=outsider).total == 0


def test_the_facet_counts_ignore_only_work_id(db):
    """面板上的计数不受"只看这一篇"影响。

    和 `facet`/`item_type` 同一条规矩：每一行的意思恒定是"点我会得到 N 篇"。
    跟着单篇走的话，点开一篇之后每一行非 0 即 1，那些数字就没人看得懂了。
    """
    work_id = _work(db, title="甲").id
    _work(db, title="乙")

    counts = count_facets(db, library_id=LIBRARY)
    page = list_library_page(db, library_id=LIBRARY, only_work_id=work_id)

    assert page.total == 1
    assert counts.total == 2


def test_select_all_filtered_in_a_single_work_view_selects_only_that_work(db):
    """「全选所有筛选结果」在单篇视图下只会选中这一篇。

    漏传 `only_work_id` 的后果和当年漏传 `query` 一样：用户看到"全选所有筛选
    结果（1）"，批量操作却作用到全库。
    """
    first = _work(db, title="第一篇").id
    _work(db, title="第二篇")

    chosen = resolve_selection(db, library_id=LIBRARY, mode="all_filtered", only_work_id=first)

    assert chosen == [first]


# ── 高级搜索 ─────────────────────────────────────────────────────────────


def _rich(db, **kwargs):
    """造一条字段齐全的文献，给搜索用。"""
    from caps.bibformats import Person

    defaults = dict(
        library_id=LIBRARY, title="Spatial omics atlas", year=2026,
        container_title="Bioinformatics", abstract="a graph learning method",
        authors=[Person(family="Zhao", given="Qing")],
    )
    defaults.update(kwargs)
    return create_work(db, **defaults)


def _titles(db, query):
    return sorted(c.work.title for c in list_library_page(db, library_id=LIBRARY, query=query).items)


def test_a_plain_word_searches_more_than_the_title(db):
    """自由词覆盖标题/作者/期刊/摘要——原来只匹配标题。"""
    _rich(db, title="Alpha", abstract="mitochondria everywhere")
    _rich(db, title="Beta", container_title="Mitochondrion")
    _rich(db, title="Gamma", abstract="nothing relevant")

    assert _titles(db, "mitochondri") == ["Alpha", "Beta"]


def test_a_bare_pmid_or_doi_matches_the_identifier_table(db):
    """PMID/DOI 存在 `work_identifiers` 这张附属表上，不是 `Work` 的列——
    用户直接把 PMID 粘进搜索框（不打 `pmid:` 字段限定）必须能搜到，不能因为
    这串数字不在 title/author/journal/abstract 等列上就 0 条结果。"""
    has_pmid = _rich(db, title="Has a pmid")
    add_identifier(db, library_id=LIBRARY, work_id=has_pmid.id, scheme="pmid", value="37453419")
    has_doi = _rich(db, title="Has a doi")
    add_identifier(db, library_id=LIBRARY, work_id=has_doi.id, scheme="doi", value="10.1038/s41586-023-0001")
    _rich(db, title="No identifier")

    assert _titles(db, "37453419") == ["Has a pmid"]
    assert _titles(db, "10.1038/s41586-023-0001") == ["Has a doi"]


def test_author_can_be_searched_by_name(db):
    from caps.bibformats import Person

    _rich(db, title="Alpha", authors=[Person(family="Zhao", given="Qing")])
    _rich(db, title="Beta", authors=[Person(family="Müller", given="Hans")])

    assert _titles(db, "zhao") == ["Alpha"]
    assert _titles(db, "author:müller") == ["Beta"]


def test_several_words_are_anded(db):
    _rich(db, title="Spatial omics atlas")
    _rich(db, title="Spatial methods review")

    assert _titles(db, "spatial atlas") == ["Spatial omics atlas"]


def test_matching_is_substring_not_whole_word(db):
    """搜 `omics` 会命中 `transcriptomics`——`ILIKE %x%` 就是子串匹配。

    这一条是**记录事实**，不是期望：要做到按词匹配得有分词和索引（Paperpile
    有自己的搜索索引，我们这边是直接打数据库）。子串匹配对"打一半就想看到结果"
    反而更友好，代价是偶尔捞多。真要改成按词匹配，那是另一轮（要先有索引）。
    """
    _rich(db, title="Spatial transcriptomics")

    assert _titles(db, "omics") == ["Spatial transcriptomics"]


def test_a_quoted_phrase_must_stay_together(db):
    _rich(db, title="Spatial omics atlas")
    _rich(db, title="Omics of spatial things")

    assert _titles(db, '"spatial omics"') == ["Spatial omics atlas"]


def test_a_dash_excludes(db):
    _rich(db, title="Spatial omics atlas")
    _rich(db, title="Spatial omics review")

    assert _titles(db, "spatial -review") == ["Spatial omics atlas"]


def test_excluding_also_keeps_rows_whose_column_is_null(db):
    """排除条件不能因为某一列是 NULL 就把那一行悄悄滤掉。

    SQL 三值逻辑：`NOT (NULL LIKE '%x%')` 是 NULL，不是真。没有 coalesce 的话
    一篇没有摘要的文献会在 `-foo` 下凭空消失。
    """
    create_work(db, library_id=LIBRARY, title="Bare record")  # 没有摘要/作者/期刊

    assert _titles(db, "-review") == ["Bare record"]


def test_field_qualifiers_narrow_to_that_field(db):
    _rich(db, title="Graph methods", abstract="nothing")
    _rich(db, title="Other", abstract="a graph learning method")

    assert _titles(db, "title:graph") == ["Graph methods"]
    assert _titles(db, "abstract:graph") == ["Other"]


def test_year_is_an_exact_match_when_it_is_a_number(db):
    _rich(db, title="Old", year=2019)
    _rich(db, title="New", year=2026)

    assert _titles(db, "year:2026") == ["New"]


def test_journal_matches_both_the_short_and_the_full_name(db):
    _rich(db, title="Short only", container_title="Bioinformatics")
    _rich(db, title="Full only", container_title=None, container_title_full="Journal of Very Long Names")

    assert _titles(db, "journal:bioinformatics") == ["Short only"]
    assert _titles(db, "journal:\"very long\"") == ["Full only"]


def test_percent_is_a_literal_not_a_wildcard(db):
    """不转义的话搜一个 `%` 会匹配全库。"""
    _rich(db, title="100% reproducible")
    _rich(db, title="Nothing special")

    assert _titles(db, "100%") == ["100% reproducible"]


def test_search_is_anded_with_the_other_filters(db):
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    hit = _rich(db, title="Spatial omics atlas")
    _rich(db, title="Spatial omics review")
    add_tag_to_work(db, library_id=LIBRARY, work_id=hit.id, tag_id=tag.id)

    page = list_library_page(db, library_id=LIBRARY, query="spatial", tag_ids=[tag.id])

    assert [c.work.title for c in page.items] == ["Spatial omics atlas"]


def test_select_all_filtered_honours_the_parsed_query(db):
    """「全选所有筛选结果」必须和列表看到的是同一批。"""
    hit = _rich(db, title="Spatial omics atlas")
    _rich(db, title="Spatial omics review")

    chosen = resolve_selection(db, library_id=LIBRARY, mode="all_filtered", query="atlas")

    assert chosen == [hit.id]


def test_every_searchable_field_has_a_column_mapping():
    """`caps.searchquery.FIELDS` 和 `domain/works` 的列映射必须对齐。

    对不齐的后果不是报错而是**静默跑偏**：面板上摆着一个字段胶囊，点了之后
    搜的却是别的东西（`note:` 就这么干过一次）。
    """
    from caps.searchquery import FIELDS
    from domain.works.service import _SEARCH_FIELD_COLUMNS

    # year 走的是整数列那条单独的分支，不在这张表里。
    assert set(FIELDS) - {"year"} == set(_SEARCH_FIELD_COLUMNS)


# ── 谁贴的：卡片上的标记 + 第七组二元分面 ────────────────────────────────


def test_cards_say_which_tags_came_from_the_ai(db):
    mine = create_tag(db, library_id=LIBRARY, name="mine")
    theirs = create_tag(db, library_id=LIBRARY, name="theirs")
    work = _work(db, title="Both kinds")
    add_tag_to_work(db, library_id=LIBRARY, work_id=work.id, tag_id=mine.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=work.id, tag_id=theirs.id, origin="ai")

    card = list_library_page(db, library_id=LIBRARY).items[0]

    assert {t.name for t in card.tags} == {"mine", "theirs"}
    # 不是 TagDTO 上的字段：同一个标签可以是人贴在 A 上、AI 贴在 B 上
    assert card.ai_tag_ids == frozenset({theirs.id})


def test_ai_tagged_is_the_seventh_binary_facet(db):
    assert {"ai_tagged", "not_ai_tagged"} <= FACETS

    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    by_ai = _work(db, title="AI tagged")
    by_hand = _work(db, title="Hand tagged")
    add_tag_to_work(db, library_id=LIBRARY, work_id=by_ai.id, tag_id=tag.id, origin="ai")
    add_tag_to_work(db, library_id=LIBRARY, work_id=by_hand.id, tag_id=tag.id)

    picked = list_library_page(db, library_id=LIBRARY, facet="ai_tagged")
    assert [c.work.title for c in picked.items] == ["AI tagged"]
    rest = list_library_page(db, library_id=LIBRARY, facet="not_ai_tagged")
    assert [c.work.title for c in rest.items] == ["Hand tagged"]

    facets = count_facets(db, library_id=LIBRARY)
    assert (facets.ai_tagged, facets.not_ai_tagged) == (1, 1)


# ── 按标签分组筛选 ──────────────────────────────────────────────────────────


def _group_with(db, name, *tag_names, library_id=LIBRARY):
    group = create_tag_group(db, library_id=library_id, name=name)
    tags = []
    for tag_name in tag_names:
        tag = create_tag(db, library_id=library_id, name=tag_name)
        add_tag_to_group(db, tag.id, group_id=group.id)
        tags.append(tag)
    return group, tags


def test_filtering_by_group_ors_within_the_group(db):
    """★ 组内 OR——和勾两个标签（AND）正好相反。同一组里两个标签各标了一篇，
    按组筛出来是两篇；按两个 tag_ids 筛出来是零篇。两条一起断言，因为这个
    对比就是这个功能存在的理由。"""
    group, (mouse, rat) = _group_with(db, "物种", "mouse", "rat")
    a = _work(db, title="About mice")
    rodent_b = _work(db, title="About rats")
    _work(db, title="Unrelated")
    add_tag_to_work(db, library_id=LIBRARY, work_id=a.id, tag_id=mouse.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=rodent_b.id, tag_id=rat.id)

    by_group = list_library_page(db, library_id=LIBRARY, group_id=group.id)
    assert by_group.total == 2

    by_both_tags = list_library_page(db, library_id=LIBRARY, tag_ids=[mouse.id, rat.id])
    assert by_both_tags.total == 0


def test_the_group_filter_is_anded_with_the_other_filters(db):
    """一个条件内部是 OR、条件之间是 AND——两层运算各自在对的那一层。
    "物种 + 已收藏" = 关于任何物种、而且我收藏了的。"""
    group, (mouse, rat) = _group_with(db, "物种", "mouse", "rat")
    starred = _work(db, title="Starred mouse")
    plain = _work(db, title="Plain rat")
    add_tag_to_work(db, library_id=LIBRARY, work_id=starred.id, tag_id=mouse.id)
    add_tag_to_work(db, library_id=LIBRARY, work_id=plain.id, tag_id=rat.id)
    set_work_starred(db, starred.id, starred=True)

    page = list_library_page(db, library_id=LIBRARY, group_id=group.id, facet="starred")
    assert [c.work.id for c in page.items] == [starred.id]


def test_an_empty_group_filters_down_to_nothing(db):
    """空集合，不是"当没筛"。用户点的那一组确实什么都没标过。"""
    group, _tags = _group_with(db, "空组")
    _work(db, title="Something")

    assert list_library_page(db, library_id=LIBRARY, group_id=group.id).total == 0


def test_a_group_from_another_library_is_rejected(db):
    """同 `folder_id` 那条库边界检查——不查的话换个 id 就能读到别人库里的东西。"""
    theirs, _tags = _group_with(db, "物种", "mouse", library_id=OTHER_LIBRARY)

    with pytest.raises(ValueError):
        list_library_page(db, library_id=LIBRARY, group_id=theirs.id)


def test_facet_counts_narrow_to_the_group(db):
    """分面面板的计数是相对**当前候选**算的，所以按组筛过之后它只数这一组里的
    （同 `tag_ids`/`folder_id`）。不传的话面板上每一行都会比列表还多。"""
    group, (mouse,) = _group_with(db, "物种", "mouse")
    inside = _work(db, title="Inside")
    outside = _work(db, title="Outside")
    add_tag_to_work(db, library_id=LIBRARY, work_id=inside.id, tag_id=mouse.id)
    set_work_starred(db, inside.id, starred=True)
    set_work_starred(db, outside.id, starred=True)

    counts = count_facets(db, library_id=LIBRARY, group_id=group.id)
    assert counts.starred == 1


def test_select_all_filtered_inside_a_group_only_takes_that_group(db):
    """「全选所有筛选结果（N）」里那个 N 是页面上的 total。漏传 `group_id`
    的后果和当年漏传 `query` 一样：看到"全选 2 篇"却对整库执行了批量操作。"""
    group, (mouse,) = _group_with(db, "物种", "mouse")
    inside = _work(db, title="Inside")
    _work(db, title="Outside")
    add_tag_to_work(db, library_id=LIBRARY, work_id=inside.id, tag_id=mouse.id)

    picked = resolve_selection(db, library_id=LIBRARY, mode="all_filtered", group_id=group.id)
    assert picked == [inside.id]


# ── 停用（2026-10-22，§46.9②）────────────────────────────────────────────


def test_a_disabled_tags_pill_is_hidden_on_the_card(db):
    """★ 停用之后卡片上那个 pill 也看不见了——"界面上彻底不可见"是它的定义。

    这是**白拿**的：卡片模型用的 `list_tags_for_work` 默认就不含停用的。
    """
    work = _work(db, title="T")
    tag = create_tag(db, library_id=LIBRARY, name="甲")
    add_tag_to_work(db, library_id=LIBRARY, work_id=work.id, tag_id=tag.id)

    assert [t.name for t in list_library_page(db, library_id=LIBRARY).items[0].tags] == ["甲"]

    set_tag_enabled(db, tag.id, enabled=False)
    assert list_library_page(db, library_id=LIBRARY).items[0].tags == ()


def test_a_stale_link_to_a_disabled_tag_still_matches_its_works(db):
    """★ 按一个已停用的标签筛（只有旧书签/过期页面能走到），**照旧筛出那几篇**。

    一开始我按"界面上彻底不可见"推成了"应该筛出 0 篇"，写了测试才想清楚不该
    那么做：`tag_ids` 走的是 `list_work_ids_for_tag`，而**同一个函数就是设置页
    上那个「N 篇」的来源**。那个数必须是真的——删标签的确认面板上写着"会从
    N 篇文献上摘掉它"，对一个停用的标签同样得说实话。为了筛选这条路给它加一个
    `include_disabled` 参数，就是给一个只有一个调用方的函数加一个分叉。

    所以停用影响的是**界面上看不见它**（侧栏、下拉、pill）和**打不上**，不是
    "把已有的关联也当不存在"。筛出来那几篇的 pill 上没有它，有点怪，但不丢
    任何信息；而把一条合法的筛选条件变成 0 篇才会让人以为数据丢了。
    """
    work = _work(db, title="T")
    tag = create_tag(db, library_id=LIBRARY, name="甲")
    add_tag_to_work(db, library_id=LIBRARY, work_id=work.id, tag_id=tag.id)
    set_tag_enabled(db, tag.id, enabled=False)

    page = list_library_page(db, library_id=LIBRARY, tag_ids=[tag.id])
    assert page.total == 1
    # 但卡片上那个 pill 还是藏着的（上面那条测试钉的就是这件事）
    assert page.items[0].tags == ()


def test_filtering_by_a_disabled_group_is_refused(db):
    """★ 按一个已停用的分组筛 → 报错，不是静默筛出全部。

    和上面那条标签的情形**刻意不一样**：停用的组在侧栏里压根没有那个小标题，
    所以能走到这儿的只有过期的页面或者旧链接。这时候"当没筛"会把整个库列出来
    （看着像功能坏了），而一句"这个分组已停用"直接说明了发生了什么。
    """
    group = create_tag_group(db, library_id=LIBRARY, name="物种")
    tag = create_tag(db, library_id=LIBRARY, name="mouse")
    add_tag_to_group(db, tag.id, group_id=group.id)
    work = _work(db, title="T")
    add_tag_to_work(db, library_id=LIBRARY, work_id=work.id, tag_id=tag.id)

    assert list_library_page(db, library_id=LIBRARY, group_id=group.id).total == 1

    set_tag_group_enabled(db, group.id, enabled=False)
    with pytest.raises(ValueError) as excinfo:
        list_library_page(db, library_id=LIBRARY, group_id=group.id)
    assert "停用" in str(excinfo.value)
