from domain.attachments import delete_attachment
from domain.pdf_chunks import list_chunks_for_work
from domain.works import create_work
from features.pdf_index import (
    index_attachment,
    index_is_stale,
    search_work,
)
from features.pdf_index.tests.conftest import attach_pdf as _attach_pdf
from features.pdf_index.tests.conftest import make_pdf

# ── index_attachment ──────────────────────────────────────────────────────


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
