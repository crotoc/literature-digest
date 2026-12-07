from domain.attachments import delete_attachment
from domain.pdf_chunks import list_chunks_for_work
from domain.works import create_work
from features.pdf_index import (
    find_main_pdf_for_index,
    index_attachment,
    index_is_stale,
    search_work,
)
from features.pdf_index.tests.conftest import attach_pdf as _attach_pdf
from features.pdf_index.tests.conftest import make_pdf

# ── find_main_pdf_for_index ──────────────────────────────────────────────


def test_find_main_pdf_for_index_returns_none_without_main(db, work_id):
    assert find_main_pdf_for_index(db, work_id) is None


def test_find_main_pdf_for_index_skips_non_pdf_main(db, library_id, work_id):
    _attach_pdf(db, library_id=library_id, work_id=work_id, digest="a" * 64, content_type="text/plain")
    assert find_main_pdf_for_index(db, work_id) is None


def test_find_main_pdf_for_index_skips_non_main_role(db, library_id, work_id):
    _attach_pdf(db, library_id=library_id, work_id=work_id, digest="a" * 64, role="other")
    assert find_main_pdf_for_index(db, work_id) is None


def test_find_main_pdf_for_index_returns_the_main_pdf(db, library_id, work_id):
    attachment = _attach_pdf(db, library_id=library_id, work_id=work_id, digest="a" * 64)
    found = find_main_pdf_for_index(db, work_id)
    assert found.id == attachment.id


# ── index_attachment ──────────────────────────────────────────────────────


def test_index_attachment_skips_when_no_main_pdf(db, work_id, blob_store):
    result = index_attachment(db, work_id, blob_store=blob_store)

    assert result.indexed is False
    assert result.chunk_count == 0


def test_index_attachment_indexes_real_pdf_text(db, library_id, work_id, blob_store):
    digest = blob_store.put(make_pdf("gene expression pathway analysis")).digest
    _attach_pdf(db, library_id=library_id, work_id=work_id, digest=digest)

    result = index_attachment(db, work_id, blob_store=blob_store)

    assert result.indexed is True
    assert result.chunk_count > 0
    hits = search_work(db, work_id, "expression")
    assert len(hits) == 1
    assert hits[0].work_id == work_id


def test_index_attachment_is_idempotent_on_reindex(db, library_id, work_id, blob_store):
    digest = blob_store.put(make_pdf("gene expression pathway analysis")).digest
    _attach_pdf(db, library_id=library_id, work_id=work_id, digest=digest)

    first = index_attachment(db, work_id, blob_store=blob_store)
    second = index_attachment(db, work_id, blob_store=blob_store)

    assert first.chunk_count == second.chunk_count
    assert len(list_chunks_for_work(db, work_id)) == second.chunk_count


def test_index_attachment_clears_stale_index_when_main_pdf_removed(db, library_id, work_id, blob_store):
    digest = blob_store.put(make_pdf("zebra migration patterns")).digest
    attachment = _attach_pdf(db, library_id=library_id, work_id=work_id, digest=digest)
    index_attachment(db, work_id, blob_store=blob_store)
    assert len(search_work(db, work_id, "zebra")) == 1

    delete_attachment(db, attachment.id)
    result = index_attachment(db, work_id, blob_store=blob_store)

    assert result.indexed is False
    assert result.chunk_count == 0
    assert search_work(db, work_id, "zebra") == []


def test_index_attachment_propagates_the_section_tag(db, library_id, work_id, blob_store):
    """章节识别本身（标题行怎么认）已经在 `caps/pdftext` 测过；这里只钉"这
    一层真的把 `caps.pdftext.Chunk.section` 传到了存进 `pdf_chunks` 的那行"——
    线路通不通，不是重新验证识别准不准。"""
    digest = blob_store.put(make_pdf("Methods")).digest
    _attach_pdf(db, library_id=library_id, work_id=work_id, digest=digest)

    index_attachment(db, work_id, blob_store=blob_store)

    chunks = list_chunks_for_work(db, work_id)
    assert chunks[0].section == "methods"


# ── search_work ───────────────────────────────────────────────────────────


def test_search_work_scopes_to_this_work_only(db, library_id, work_id, blob_store):
    other_work_id = create_work(db, library_id=library_id, title="另一篇").id

    digest_a = blob_store.put(make_pdf("shared keyword appears here")).digest
    digest_b = blob_store.put(make_pdf("shared keyword appears there too")).digest
    _attach_pdf(db, library_id=library_id, work_id=work_id, digest=digest_a)
    _attach_pdf(db, library_id=library_id, work_id=other_work_id, digest=digest_b)

    index_attachment(db, work_id, blob_store=blob_store)
    index_attachment(db, other_work_id, blob_store=blob_store)

    hits = search_work(db, work_id, "shared")
    assert len(hits) == 1
    assert hits[0].work_id == work_id


# ── index_is_stale ────────────────────────────────────────────────────────


def test_index_is_stale_after_a_newer_main_pdf_is_attached(db, library_id, work_id, blob_store):
    old = blob_store.put(make_pdf("old version")).digest
    _attach_pdf(db, library_id=library_id, work_id=work_id, digest=old)
    assert index_is_stale(db, work_id) is False  # 还没索引，谈不上过期

    index_attachment(db, work_id, blob_store=blob_store)
    assert index_is_stale(db, work_id) is False

    new = blob_store.put(make_pdf("new version")).digest
    _attach_pdf(db, library_id=library_id, work_id=work_id, digest=new)
    assert index_is_stale(db, work_id) is True

    index_attachment(db, work_id, blob_store=blob_store)
    assert index_is_stale(db, work_id) is False
