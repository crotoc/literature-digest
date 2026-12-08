import pytest

from caps.bibformats import Person
from domain.attachments import create_attachment
from domain.folders import create_folder
from domain.tags import (
    add_tag_to_group,
    add_tag_to_work,
    create_tag,
    create_tag_group,
    set_tag_group_enabled,
)
from domain.works import add_identifier, create_work, soft_delete_work
from features.library_browse.service import (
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


def test_list_library_page_trash_view_shows_only_deleted(db):
    _work(db, title="Kept")
    gone = _work(db, title="Gone")
    soft_delete_work(db, gone.id)

    page = list_library_page(db, library_id=LIBRARY, view="trash")
    assert [c.work.id for c in page.items] == [gone.id]
    assert page.total == 1


# ── list_library_page：按标签 / 文件夹筛选 ───────────────────────────────────


def test_list_library_page_rejects_tag_from_other_library(db):
    foreign_tag = create_tag(db, library_id=OTHER_LIBRARY, name="foreign")
    with pytest.raises(ValueError, match="tag_id"):
        list_library_page(db, library_id=LIBRARY, tag_ids=[foreign_tag.id])


def test_list_library_page_rejects_folder_from_other_library(db):
    foreign_folder = create_folder(db, library_id=OTHER_LIBRARY, name="foreign")
    with pytest.raises(ValueError, match="folder_id"):
        list_library_page(db, library_id=LIBRARY, folder_id=foreign_folder.id)


# ── resolve_selection ───────────────────────────────────────────────────────


def test_resolve_selection_explicit_mode_drops_ids_from_other_library(db):
    mine = _work(db, title="Mine")
    foreign = _work(db, library_id=OTHER_LIBRARY, title="Foreign")

    result = resolve_selection(db, library_id=LIBRARY, mode="explicit", work_ids=[mine.id, foreign.id])
    assert result == [mine.id]


# ── list_library_page：query 搜索 ────────────────────────────────────────────


def test_resolve_selection_all_filtered_honors_query(db):
    matched = _work(db, title="Deep Learning Survey")
    _work(db, title="Shallow Networks")

    result = resolve_selection(db, library_id=LIBRARY, mode="all_filtered", query="deep")
    assert result == [matched.id]


# ── count_facets ─────────────────────────────────────────────────────────────


def test_count_facets_mixed(db):
    tag = create_tag(db, library_id=LIBRARY, name="genomics")
    has_tag = _work(db, title="Has tag")
    add_tag_to_work(db, library_id=LIBRARY, work_id=has_tag.id, tag_id=tag.id)
    _work(db, title="No tag")

    facets = count_facets(db, library_id=LIBRARY)
    assert facets.total == 2
    assert facets.has_label == 1 and facets.no_label == 1
    assert facets.has_pdf == 0 and facets.no_pdf == 2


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


def test_negated_facet_in_trash_view_only_sees_deleted_works(db):
    # 取反要物化候选集合，那一次查询必须带上 deleted_only——漏了的话回收站里
    # 点「No PDF」会把没删的也列出来。
    live = _work(db, title="Live")
    trashed = _work(db, title="Trashed")
    soft_delete_work(db, trashed.id)
    assert live  # 它不该出现在下面的结果里

    page = list_library_page(db, library_id=LIBRARY, view="trash", facet="no_pdf")
    assert [c.work.title for c in page.items] == ["Trashed"]


def test_select_all_filtered_respects_the_active_facet(db):
    """「全选所有筛选结果（N）」里的 N 是带分面的 total，展开也必须带。

    漏传的话用户看到"全选所有筛选结果（1）"，实际对 2 篇执行了批量操作。
    """
    with_pdf = _work(db, title="Has pdf")
    _pdf(db, with_pdf, "d1")
    _work(db, title="No pdf")

    picked = resolve_selection(db, library_id=LIBRARY, mode="all_filtered", facet="has_pdf")
    assert picked == [with_pdf.id]


# ── 只看这一篇 ───────────────────────────────────────────────────────────


def test_only_work_id_from_another_library_yields_nothing(db):
    """不属于这个库的 id 筛出 0 篇，不是报错、更不是把别人的东西列出来。

    页面层另有一道归属校验（`_require_work_in_library` → 404），这里是第二道：
    `_restrict_to_one_work` 是和候选集合取交集，天然关死了跨库。
    """
    outsider = _work(db, library_id=OTHER_LIBRARY, title="别人的").id

    assert list_library_page(db, library_id=LIBRARY, only_work_id=outsider).total == 0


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

    defaults = dict(
        library_id=LIBRARY, title="Spatial omics atlas", year=2026,
        container_title="Bioinformatics", abstract="a graph learning method",
        authors=[Person(family="Zhao", given="Qing")],
    )
    defaults.update(kwargs)
    return create_work(db, **defaults)


def _titles(db, query):
    return sorted(c.work.title for c in list_library_page(db, library_id=LIBRARY, query=query).items)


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


def test_excluding_also_keeps_rows_whose_column_is_null(db):
    """排除条件不能因为某一列是 NULL 就把那一行悄悄滤掉。

    SQL 三值逻辑：`NOT (NULL LIKE '%x%')` 是 NULL，不是真。没有 coalesce 的话
    一篇没有摘要的文献会在 `-foo` 下凭空消失。
    """
    create_work(db, library_id=LIBRARY, title="Bare record")  # 没有摘要/作者/期刊

    assert _titles(db, "-review") == ["Bare record"]


def test_every_searchable_field_has_a_column_mapping():
    """`caps.searchquery.FIELDS` 和 `domain/works` 的列映射必须对齐。

    对不齐的后果不是报错而是**静默跑偏**：面板上摆着一个字段胶囊，点了之后
    搜的却是别的东西（`note:` 就这么干过一次）。
    """
    from caps.searchquery import FIELDS
    from domain.works.service import _SEARCH_FIELD_COLUMNS

    # year 走的是整数列那条单独的分支，不在这张表里。
    assert set(FIELDS) - {"year"} == set(_SEARCH_FIELD_COLUMNS)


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


def test_a_group_from_another_library_is_rejected(db):
    """同 `folder_id` 那条库边界检查——不查的话换个 id 就能读到别人库里的东西。"""
    theirs, _tags = _group_with(db, "物种", "mouse", library_id=OTHER_LIBRARY)

    with pytest.raises(ValueError):
        list_library_page(db, library_id=LIBRARY, group_id=theirs.id)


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
