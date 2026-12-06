from domain.pdf_chunks.service import (
    ChunkInput,
    clear_index,
    index_work,
    list_chunks_for_section,
    list_chunks_for_work,
    list_sections_for_work,
    search,
)

WORK_A = 101
WORK_B = 102


def _chunk(*, page=1, char_start=0, char_end=10, hash="h", text="text", section=None):
    return ChunkInput(
        page=page, char_start=char_start, char_end=char_end, hash=hash, text=text, section=section
    )


# ── index_work / list_chunks_for_work ────────────────────────────────────


def test_index_work_stores_chunks_in_order(db):
    chunks = [
        _chunk(page=2, char_start=0, hash="b", text="second page"),
        _chunk(page=1, char_start=10, hash="a2", text="first page second half"),
        _chunk(page=1, char_start=0, hash="a1", text="first page first half"),
    ]
    index_work(db, WORK_A, chunks)

    stored = list_chunks_for_work(db, WORK_A)
    assert [(c.page, c.char_start) for c in stored] == [(1, 0), (1, 10), (2, 0)]


def test_index_work_on_empty_chunks_is_not_an_error(db):
    """`caps/pdftext` 判定没有文本层时传空列表——诚实反映"现在没有可检索的正文"。"""
    result = index_work(db, WORK_A, [])
    assert result == []
    assert list_chunks_for_work(db, WORK_A) == []


def test_reindex_is_idempotent_and_drops_old_chunks(db):
    index_work(db, WORK_A, [_chunk(hash="old", text="old version text")])
    index_work(db, WORK_A, [_chunk(hash="new", text="new version text")])

    stored = list_chunks_for_work(db, WORK_A)
    assert [c.hash for c in stored] == ["new"]


def test_index_work_does_not_touch_other_works(db):
    index_work(db, WORK_A, [_chunk(hash="a", text="belongs to a")])
    index_work(db, WORK_B, [_chunk(hash="b", text="belongs to b")])

    assert [c.hash for c in list_chunks_for_work(db, WORK_A)] == ["a"]
    assert [c.hash for c in list_chunks_for_work(db, WORK_B)] == ["b"]


def test_index_work_stores_and_returns_section(db):
    index_work(db, WORK_A, [_chunk(hash="a", text="procedure text", section="methods")])
    stored = list_chunks_for_work(db, WORK_A)
    assert stored[0].section == "methods"


def test_index_work_defaults_section_to_none(db):
    """没传 `section`（旧调用点/没识别出标题）—— `None`，不是空字符串。"""
    index_work(db, WORK_A, [_chunk(hash="a")])
    assert list_chunks_for_work(db, WORK_A)[0].section is None


# ── clear_index ───────────────────────────────────────────────────────────


def test_clear_index_removes_all_chunks_for_a_work(db):
    index_work(db, WORK_A, [_chunk(hash="a1"), _chunk(hash="a2", char_start=10)])

    deleted = clear_index(db, WORK_A)

    assert deleted == 2
    assert list_chunks_for_work(db, WORK_A) == []


def test_clear_index_on_work_with_no_chunks_returns_zero(db):
    assert clear_index(db, WORK_A) == 0


def test_clear_index_leaves_other_works_alone(db):
    index_work(db, WORK_A, [_chunk(hash="a")])
    index_work(db, WORK_B, [_chunk(hash="b")])

    clear_index(db, WORK_A)

    assert list_chunks_for_work(db, WORK_A) == []
    assert [c.hash for c in list_chunks_for_work(db, WORK_B)] == ["b"]


# ── search：FTS5 命中/排序/短语/范围/同步 ──────────────────────────────────


def test_search_finds_matching_chunk(db):
    index_work(db, WORK_A, [_chunk(page=3, hash="a", text="the gene expression pathway")])

    hits = search(db, "expression")

    assert len(hits) == 1
    assert hits[0].work_id == WORK_A
    assert hits[0].page == 3
    assert "expression" in hits[0].snippet


def test_search_no_match_returns_empty(db):
    index_work(db, WORK_A, [_chunk(text="completely unrelated content")])
    assert search(db, "zebra") == []


def test_search_orders_more_relevant_chunk_first(db):
    """`dense` 里 "cat" 占了全部正文、`sparse` 里只出现一次——bm25 该把 dense 排前面。"""
    index_work(
        db,
        WORK_A,
        [
            _chunk(hash="sparse", page=1, text="cat appears once in a long document about several dogs"),
            _chunk(hash="dense", page=2, char_start=100, text="cat cat cat"),
        ],
    )

    hits = search(db, "cat")

    assert len(hits) == 2
    assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)
    assert hits[0].page == 2  # dense 排第一


def test_search_phrase_query_requires_adjacent_words(db):
    """`phrase` 里 "machine learning" 相邻；`not-phrase` 两个词都有但顺序反了、不相邻——
    短语查询只应该命中前者。"""
    index_work(
        db,
        WORK_A,
        [
            _chunk(hash="phrase", char_start=0, text="machine learning for gene expression analysis"),
            _chunk(
                hash="not-phrase",
                char_start=100,
                text="gene expression differs when learning machine process",
            ),
        ],
    )

    hits = search(db, '"machine learning"')

    matched_chunk = next(c for c in list_chunks_for_work(db, WORK_A) if c.char_start == 0)
    assert len(hits) == 1
    assert matched_chunk.hash == "phrase"


def test_search_scopes_to_work_id_when_given(db):
    index_work(db, WORK_A, [_chunk(hash="a", text="shared keyword appears here")])
    index_work(db, WORK_B, [_chunk(hash="b", text="shared keyword appears here too")])

    hits = search(db, "shared", work_id=WORK_A)

    assert len(hits) == 1
    assert hits[0].work_id == WORK_A


def test_search_respects_limit(db):
    chunks = [_chunk(char_start=i * 10, hash=f"h{i}", text="repeated keyword here") for i in range(5)]
    index_work(db, WORK_A, chunks)

    assert len(search(db, "repeated", limit=2)) == 2
    assert len(search(db, "repeated", limit=10)) == 5


def test_search_reflects_reindex_not_stale_data(db):
    index_work(db, WORK_A, [_chunk(hash="old", text="zebra migration patterns")])
    assert len(search(db, "zebra")) == 1

    index_work(db, WORK_A, [_chunk(hash="new", text="completely different subject")])

    assert search(db, "zebra") == []
    assert len(search(db, "different")) == 1


# ── search：按 section 过滤 ─────────────────────────────────────────────────


def test_search_scopes_to_section_when_given(db):
    index_work(
        db,
        WORK_A,
        [
            _chunk(hash="m", page=2, text="shared keyword in methods", section="methods"),
            _chunk(hash="r", page=4, text="shared keyword in results", section="results"),
        ],
    )

    hits = search(db, "shared", section="methods")

    assert len(hits) == 1
    assert hits[0].page == 2


def test_search_without_section_filter_covers_every_section(db):
    index_work(
        db,
        WORK_A,
        [
            _chunk(hash="m", text="shared keyword in methods", section="methods"),
            _chunk(hash="r", char_start=100, text="shared keyword in results", section="results"),
        ],
    )

    assert len(search(db, "shared")) == 2


def test_search_with_section_filter_excludes_chunks_with_unknown_section(db):
    """精确相等：`section="methods"` 不该把 `section IS NULL`（没识别出标题）
    的块也捞进来——调用方明确要求"只看方法部分"时,混进"不知道属于哪"的内容
    比少命中几个块更糟（见 `search` 的 docstring）。"""
    index_work(
        db,
        WORK_A,
        [
            _chunk(hash="m", text="shared keyword in methods", section="methods"),
            _chunk(hash="u", char_start=100, text="shared keyword with unknown section", section=None),
        ],
    )

    hits = search(db, "shared", section="methods")

    assert len(hits) == 1
    assert hits[0].section == "methods"


def test_search_result_carries_the_section_label(db):
    index_work(db, WORK_A, [_chunk(hash="a", text="a conserved keyword", section="discussion")])
    hits = search(db, "conserved")
    assert hits[0].section == "discussion"


# ── list_sections_for_work ───────────────────────────────────────────────


def test_list_sections_for_work_dedupes_in_first_seen_order(db):
    index_work(
        db,
        WORK_A,
        [
            _chunk(hash="a", page=1, char_start=0, section="introduction"),
            _chunk(hash="b", page=2, char_start=0, section="methods"),
            _chunk(hash="c", page=2, char_start=200, section="methods"),  # 重复，只出现一次
            _chunk(hash="d", page=3, char_start=0, section="results"),
        ],
    )

    assert list_sections_for_work(db, WORK_A) == ["introduction", "methods", "results"]


def test_list_sections_for_work_excludes_none(db):
    index_work(
        db, WORK_A,
        [_chunk(hash="a", section=None), _chunk(hash="b", char_start=100, section="results")],
    )
    assert list_sections_for_work(db, WORK_A) == ["results"]


def test_list_sections_for_work_empty_when_nothing_recognized(db):
    index_work(db, WORK_A, [_chunk(hash="a", section=None)])
    assert list_sections_for_work(db, WORK_A) == []


def test_list_sections_for_work_scopes_to_the_work(db):
    index_work(db, WORK_A, [_chunk(hash="a", section="methods")])
    index_work(db, WORK_B, [_chunk(hash="b", section="results")])
    assert list_sections_for_work(db, WORK_A) == ["methods"]


# ── list_chunks_for_section ───────────────────────────────────────────────


def test_list_chunks_for_section_returns_only_that_section_in_reading_order(db):
    index_work(
        db,
        WORK_A,
        [
            _chunk(hash="m2", page=2, char_start=100, text="second methods chunk", section="methods"),
            _chunk(hash="r1", page=3, char_start=0, text="a results chunk", section="results"),
            _chunk(hash="m1", page=2, char_start=0, text="first methods chunk", section="methods"),
        ],
    )

    chunks = list_chunks_for_section(db, WORK_A, "methods")

    assert [c.hash for c in chunks] == ["m1", "m2"]


def test_list_chunks_for_section_respects_limit(db):
    chunks_in = [_chunk(hash=f"m{i}", char_start=i * 10, section="methods") for i in range(5)]
    index_work(db, WORK_A, chunks_in)
    assert len(list_chunks_for_section(db, WORK_A, "methods", limit=2)) == 2


def test_list_chunks_for_section_empty_when_no_match(db):
    index_work(db, WORK_A, [_chunk(hash="a", section="methods")])
    assert list_chunks_for_section(db, WORK_A, "results") == []
