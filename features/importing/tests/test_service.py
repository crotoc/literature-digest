import json

import pytest

from domain.jobs import list_jobs
from domain.libraries import LibraryNotFound
from domain.tags import create_tag, list_tags, list_tags_for_work, set_tag_enabled
from domain.works import (
    add_identifier,
    create_work,
    find_by_identifier,
    get_work,
    list_duplicate_candidates,
    list_identifiers,
    list_works,
)
from features.importing.service import JOB_KIND_ITEM, ImportParseFailed, import_records

ACCOUNT = 1
OTHER_ACCOUNT = 2


def _csl(**overrides):
    item = {
        "id": "rec1",
        "type": "article-journal",
        "title": "Gene expression in X",
        "author": [{"family": "Smith", "given": "Jane"}],
        "issued": {"date-parts": [[2020, 3, 1]]},
    }
    item.update(overrides)
    return item


def _raw(*items):
    return json.dumps(list(items))


def test_import_creates_new_work_and_attaches_identifier(db, library_id):
    raw = _raw(_csl(DOI="10.1000/abc"))

    result = import_records(db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text=raw)

    assert [o.status for o in result.outcomes] == ["created"]
    work = find_by_identifier(db, library_id=library_id, scheme="doi", value="10.1000/abc")
    assert work is not None and work.id == result.outcomes[0].work_id
    assert result.job.status == "succeeded"
    # `tags_*` 两个键是 2026-10-26 加的（Zotero 的 keywords → 标签）。这里
    # 继续写**完整的 dict** 而不是只挑几个键断言：counts 是父 job 对外的全部
    # 说法，多一个键少一个键都该有人看见——消费方（结果页、jobs 页）就是按这
    # 个形状读的。
    assert result.job.counts == {
        "total": 1,
        "created": 1,
        "merged": 0,
        "flagged_duplicate": 0,
        "failed": 0,
        "tags_applied": 0,
        "tags_skipped": 0,
    }


def test_import_same_doi_second_time_merges_and_fills_missing_fields_only(db, library_id):
    first = _raw(_csl(DOI="10.1000/abc", title="Original Title"))
    import_records(db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text=first)

    second = _raw(_csl(DOI="10.1000/abc", title="Different Title", abstract="Filled in abstract"))
    result = import_records(db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text=second)

    assert [o.status for o in result.outcomes] == ["merged"]
    work = get_work(db, result.outcomes[0].work_id)
    assert work.title == "Original Title"  # 已有字段不被覆盖
    assert work.abstract == "Filled in abstract"  # 原来是空，补上了
    assert len(list_works(db, library_id=library_id)) == 1  # 没有多建一条


def test_import_without_identifier_flags_title_year_duplicate(db, library_id):
    first = _raw(_csl(id="rec-a"))
    r1 = import_records(db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text=first)
    first_work_id = r1.outcomes[0].work_id
    assert r1.outcomes[0].status == "created"

    second = _raw(_csl(id="rec-b"))  # 相同标题+年份，同样没有标识符
    r2 = import_records(db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text=second)

    outcome = r2.outcomes[0]
    assert outcome.status == "flagged_duplicate"
    assert outcome.work_id != first_work_id
    assert len(outcome.duplicate_candidate_ids) == 1

    candidates = list_duplicate_candidates(db, library_id=library_id)
    match = [c for c in candidates if c.id == outcome.duplicate_candidate_ids[0]][0]
    assert match.work_id == outcome.work_id
    assert match.candidate_work_id == first_work_id
    assert match.reason == "title_year_key_match"


def test_import_unsupported_format_raises_without_creating_job(db, library_id):
    with pytest.raises(ImportParseFailed):
        import_records(db, account_id=ACCOUNT, library_id=library_id, format="unknown", raw_text="[]")

    assert list_jobs(db, account_id=ACCOUNT) == []


def test_import_malformed_json_raises_parse_failed(db, library_id):
    with pytest.raises(ImportParseFailed):
        import_records(
            db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text="{not valid"
        )


def test_import_rejects_account_without_library_access(db, library_id):
    with pytest.raises(LibraryNotFound):
        import_records(
            db, account_id=OTHER_ACCOUNT, library_id=library_id, format="csljson", raw_text=_raw(_csl())
        )


def test_import_item_failure_is_isolated_from_other_items(db, library_id):
    work_a = create_work(db, library_id=library_id, title="Existing A")
    add_identifier(db, library_id=library_id, work_id=work_a.id, scheme="doi", value="10.1000/conflict")
    work_b = create_work(db, library_id=library_id, title="Existing B")
    add_identifier(db, library_id=library_id, work_id=work_b.id, scheme="pmid", value="999")

    # 这条记录的 DOI 命中 work_a（触发合并），但它的 PMID 已经属于另一条
    # 完全不同的 work_b——这是真实的标识符冲突，应该让这一条失败，而不是
    # 静默吞掉或者打断整批导入。
    conflicting = _csl(id="bad", DOI="10.1000/conflict", PMID="999")
    clean = _csl(id="good", title="Brand New", DOI="10.1000/clean")
    raw = _raw(conflicting, clean)

    result = import_records(db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text=raw)

    assert [o.status for o in result.outcomes] == ["failed", "created"]
    assert result.outcomes[0].work_id is None
    assert result.outcomes[0].reason is not None
    assert result.job.status == "failed"
    assert result.job.counts["failed"] == 1
    assert result.job.counts["created"] == 1


def test_import_creates_one_child_job_per_record(db, library_id):
    raw = _raw(_csl(id="a", DOI="10.1000/a"), _csl(id="b", DOI="10.1000/b"))

    result = import_records(db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text=raw)

    children = list_jobs(db, account_id=ACCOUNT, parent_job_id=result.job.id)
    assert len(children) == 2
    assert {c.kind for c in children} == {JOB_KIND_ITEM}
    assert {c.status for c in children} == {"succeeded"}


def test_import_empty_list_produces_zero_item_successful_job(db, library_id):
    result = import_records(db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text="[]")

    assert result.outcomes == ()
    assert result.job.status == "succeeded"
    assert result.job.counts["total"] == 0


# ── keywords → 标签 ───────────────────────────────────────────────────────
#
# Zotero 的 `keywords=` / RIS 的 `KW` / CSL-JSON 的 `keyword`。关键词本身由
# `caps/bibformats.keywords_of` 读（三种格式一个答案），"算不算同一个标签"
# 由 `domain/tags.canonical_tag_key` 判。这里测的是把两者接起来的那段策略。


def test_keywords_become_tags_by_default(db, library_id):
    raw = _raw(_csl(DOI="10.1000/kw1", keyword="crispr, gene editing"))

    result = import_records(db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text=raw)

    work_id = result.outcomes[0].work_id
    assert sorted(t.name for t in list_tags_for_work(db, work_id)) == ["crispr", "gene editing"]
    assert result.job.counts["tags_applied"] == 2
    assert result.job.counts["tags_skipped"] == 0


def test_keywords_can_be_turned_off(db, library_id):
    raw = _raw(_csl(DOI="10.1000/kw2", keyword="crispr"))

    result = import_records(
        db, account_id=ACCOUNT, library_id=library_id, format="csljson",
        raw_text=raw, apply_keywords=False,
    )

    assert list_tags_for_work(db, result.outcomes[0].work_id) == []
    assert list_tags(db, library_id=library_id) == []
    assert result.job.counts["tags_applied"] == 0


def test_a_keyword_aligns_to_the_spelling_the_library_already_uses(db, library_id):
    """★ 用户 2026-10-20 反馈过的那个病：`单细胞` 和 `single-cell` 被算成两个。
    库里已经在用 `CRISPR`，Zotero 里写的是 `crispr`，就还打 `CRISPR`——**不新建
    一个只差大小写的**。

    既断言打上的是已有那个，也断言标签池**还是只有一个**：只看前一半的话，
    "新建了 crispr 但碰巧也打上了 CRISPR" 也能过。
    """
    create_tag(db, library_id=library_id, name="CRISPR")
    raw = _raw(_csl(DOI="10.1000/kw3", keyword="crispr"))

    result = import_records(db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text=raw)

    assert [t.name for t in list_tags_for_work(db, result.outcomes[0].work_id)] == ["CRISPR"]
    assert [t.name for t in list_tags(db, library_id=library_id)] == ["CRISPR"]


def test_a_keyword_that_only_differs_in_plural_form_aligns_to_the_existing_tag(db, library_id):
    """`canonical_tag_key` 只认大小写/连字符，不认单复数——库里已经有
    `biomarker`，Zotero 的关键词写的是 `biomarkers`，对齐逻辑靠
    `canonical_tag_key_aliases` 多认这一种写法，不新建一个只差单复数的标签。
    和 `features/ai_enrichment` 那边同一个病、同一个函数修的（2026-12-03）。
    """
    create_tag(db, library_id=library_id, name="biomarker")
    raw = _raw(_csl(DOI="10.1000/kw-plural", keyword="biomarkers"))

    result = import_records(db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text=raw)

    assert [t.name for t in list_tags_for_work(db, result.outcomes[0].work_id)] == ["biomarker"]
    assert [t.name for t in list_tags(db, library_id=library_id)] == ["biomarker"]


def test_a_disabled_tag_is_skipped_and_not_recreated_under_another_spelling(db, library_id):
    """★ 停用就是用户说过"别用它"。导入既不该打上它，也不该换个写法把它新建
    回来——所以这里断言标签池**没有变大**（只断言"没打上"的话，新建一个
    启用的 `crispr` 也能过，而那正好绕过了用户那条设置）。

    "打不上"这句话是 `domain/tags.add_tag_to_work` 说的（抛 `TagDisabled`），
    `features/importing` 不重复判一遍——承重的是对齐到 `CRISPR` 这个写法，
    见 `_apply_keywords` 里那段说明。

    而且这条记录本身必须还是 `created`：标签打不上不是文献导入失败。
    """
    tag = create_tag(db, library_id=library_id, name="CRISPR")
    set_tag_enabled(db, tag.id, enabled=False)
    raw = _raw(_csl(DOI="10.1000/kw4", keyword="crispr, gene editing"))

    result = import_records(db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text=raw)

    assert [o.status for o in result.outcomes] == ["created"]
    assert result.job.status == "succeeded"
    assert [t.name for t in list_tags_for_work(db, result.outcomes[0].work_id)] == ["gene editing"]
    # `include_disabled=True`：默认那个视图看不见停用的标签，用它断言的话
    # "把 CRISPR 删了" 和 "把它停用着不动" 是同一句话。
    pool = list_tags(db, library_id=library_id, include_disabled=True)
    assert sorted(tag.name for tag in pool) == ["CRISPR", "gene editing"]
    assert result.job.counts["tags_applied"] == 1
    assert result.job.counts["tags_skipped"] == 1


def test_two_records_sharing_a_new_keyword_make_one_tag(db, library_id):
    """★ 标签池**一批只读一次**，新建的标签由 `_apply_keywords` 写回那个 dict。
    不写回的话第二条记录看不见第一条刚建的标签——而 `create_tag` 对完全同名
    是幂等的，所以会"碰巧"还是一个标签，看不出 bug。这里用**不同写法**让它
    现形：`Single-Cell` 和 `single cell` 同键不同名。
    """
    # 标题故意不同：`_csl` 的默认标题一样，两条就会撞上 title_year_key 的
    # 疑似重复判定，第二条变成 flagged_duplicate——那测的就不是标签了。
    raw = _raw(
        _csl(id="a", DOI="10.1000/kw5a", title="First Paper", keyword="Single-Cell"),
        _csl(id="b", DOI="10.1000/kw5b", title="Second Paper", keyword="single cell"),
    )

    result = import_records(db, account_id=ACCOUNT, library_id=library_id, format="csljson", raw_text=raw)

    assert [o.status for o in result.outcomes] == ["created", "created"]
    assert [t.name for t in list_tags(db, library_id=library_id)] == ["Single-Cell"]
    for outcome in result.outcomes:
        assert [t.name for t in list_tags_for_work(db, outcome.work_id)] == ["Single-Cell"]


def test_keywords_also_land_when_the_record_merges_into_an_existing_work(db, library_id):
    """合并是"同一篇文献的另一份记录"，它带来的关键词是关于这篇的新信息。"""
    import_records(
        db, account_id=ACCOUNT, library_id=library_id, format="csljson",
        raw_text=_raw(_csl(DOI="10.1000/kw6")),
    )
    result = import_records(
        db, account_id=ACCOUNT, library_id=library_id, format="csljson",
        raw_text=_raw(_csl(DOI="10.1000/kw6", keyword="crispr")),
    )

    assert [o.status for o in result.outcomes] == ["merged"]
    assert [t.name for t in list_tags_for_work(db, result.outcomes[0].work_id)] == ["crispr"]


def test_ris_keywords_work_too(db, library_id):
    """RIS 把 `KW` 存成 list（出现多次）或字符串（只出现一次），而消费方不该
    知道这件事——`keywords_of` 两种都认。
    """
    text = "TY  - JOUR\nTI  - A RIS Paper\nDO  - 10.1000/kw7\nKW  - crispr\nKW  - gene editing\nER  -\n"

    result = import_records(db, account_id=ACCOUNT, library_id=library_id, format="ris", raw_text=text)

    assert sorted(t.name for t in list_tags_for_work(db, result.outcomes[0].work_id)) == [
        "crispr", "gene editing"
    ]


# ── ISSN / ISBN 不是查重键 ───────────────────────────────────────────────


def test_two_papers_from_the_same_journal_are_not_merged(db, library_id):
    """★ 2026-10-28 的真 bug：`IDENTIFIER_SCHEMES_FOR_MATCHING` 里有 `issn`，
    而 ISSN 标识的是**期刊**不是文章。于是同一个期刊的第二篇会命中第一篇、
    走合并分支，两篇并成一条——没有任何一步会报错。

    实证：12 个真实 PMID 里有三篇 Ageing Research Reviews，并成了一条 work，
    那条 work 身上挂着三个 DOI、三个 PMID。
    """
    raw = (
        "@article{a,\n"
        "  title = {First Paper},\n  journal = {Ageing Research Reviews},\n"
        "  issn = {1872-9649},\n  doi = {10.1016/j.arr.2023.000001},\n}\n\n"
        "@article{b,\n"
        "  title = {Second Paper},\n  journal = {Ageing Research Reviews},\n"
        "  issn = {1872-9649},\n  doi = {10.1016/j.arr.2023.000002},\n}\n"
    )
    result = import_records(
        db, account_id=ACCOUNT, library_id=library_id, format="bibtex", raw_text=raw,
        apply_keywords=False,
    )

    statuses = [o.status for o in result.outcomes]
    assert statuses == ["created", "created"], f"两篇同刊文章被判成了同一篇：{statuses}"
    work_ids = {o.work_id for o in result.outcomes}
    assert len(work_ids) == 2, f"两篇应该是两条 work，实际 {work_ids}"


def test_the_issn_does_not_go_into_the_identifier_table_at_all(db, library_id):
    """ISSN 不落 `work_identifiers`。那张表上有
    `UniqueConstraint(library_id, scheme, value_norm)`，含义是"这个值在这个库
    里唯一指向一条 work"——期刊 ISSN 永远满足不了，塞进去就是等着第二篇同刊
    文章撞上去（撞上去之后是整条导入失败，比合并更难查）。"""
    raw = ("@article{a,\n  title = {Only One},\n  issn = {1872-9649},\n"
           "  doi = {10.1016/j.arr.2023.000003},\n}\n")
    result = import_records(
        db, account_id=ACCOUNT, library_id=library_id, format="bibtex", raw_text=raw,
        apply_keywords=False,
    )
    work_id = result.outcomes[0].work_id
    schemes = {row.scheme: row.value for row in list_identifiers(db, work_id)}
    assert "issn" not in schemes, f"ISSN 不该进这张表：{schemes}"
    assert schemes.get("doi") == "10.1016/j.arr.2023.000003"


def test_the_same_doi_twice_still_merges(db, library_id):
    """把 issn 删掉不能顺手把真正的查重也关掉——同一个 DOI 仍然必须合并。"""
    raw = ("@article{a,\n  title = {Same Paper},\n  doi = {10.1/same},\n}\n\n"
           "@article{b,\n  title = {Same Paper Again},\n  doi = {10.1/same},\n}\n")
    result = import_records(
        db, account_id=ACCOUNT, library_id=library_id, format="bibtex", raw_text=raw,
        apply_keywords=False,
    )
    assert [o.status for o in result.outcomes] == ["created", "merged"]
    assert len({o.work_id for o in result.outcomes}) == 1
