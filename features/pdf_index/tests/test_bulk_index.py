
from domain.jobs import claim_next_job, list_child_jobs
from domain.works import create_work
from features.pdf_index import JOB_KIND_BULK_INDEX, enqueue_bulk_index, run_bulk_index_job, search_work
from features.pdf_index.tests.conftest import attach_pdf, make_pdf

ACCOUNT = 1


def _claim(db):
    claimed = claim_next_job(db, kinds=[JOB_KIND_BULK_INDEX], worker_id="test-worker", lease_seconds=600)
    assert claimed is not None, "排了队却抢不到——是不是 kind 写错了"
    return claimed


def test_enqueueing_only_queues_and_indexes_nothing(db, library_id, work_id, blob_store):
    digest = blob_store.put(make_pdf("gene expression pathway")).digest
    attach_pdf(db, library_id=library_id, work_id=work_id, digest=digest)

    job = enqueue_bulk_index(db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id])

    assert job.status == "queued"
    assert job.counts == {"total": 1, "done": 0, "skipped": 0, "failed": 0}
    assert list_child_jobs(db, job.id) == []
    assert search_work(db, work_id, "expression") == []


def test_bulk_index_isolates_per_item_failure(db, library_id, blob_store):
    good = create_work(db, library_id=library_id, title="good").id
    bad = create_work(db, library_id=library_id, title="bad - content_type 记错了").id
    good_digest = blob_store.put(make_pdf("good content")).digest
    attach_pdf(db, library_id=library_id, work_id=good, digest=good_digest)
    bad_digest = blob_store.put(b"this is not a pdf at all").digest
    attach_pdf(db, library_id=library_id, work_id=bad, digest=bad_digest)

    enqueue_bulk_index(db, account_id=ACCOUNT, library_id=library_id, work_ids=[good, bad])
    result = run_bulk_index_job(db, _claim(db), blob_store=blob_store)

    assert result.job.status == "failed"
    assert result.job.counts == {"total": 2, "done": 1, "skipped": 0, "failed": 1}
    assert {o.work_id: o.status for o in result.outcomes} == {good: "done", bad: "failed"}
    failed_children = [c for c in list_child_jobs(db, result.job.id) if c.status == "failed"]
    assert len(failed_children) == 1
    assert len(search_work(db, good, "good")) == 1  # 坏的那篇没有连累好的那篇


def test_bulk_index_has_no_open_transaction_while_parsing(db, library_id, work_id, blob_store, monkeypatch):
    """§12.2：解析 PDF 是慢的 CPU 活，那时手上不能有没提交的写事务。"""
    import features.pdf_index.service as service

    attach_pdf(db, library_id=library_id, work_id=work_id, digest=blob_store.put(make_pdf("hello")).digest)
    enqueue_bulk_index(db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id])
    job = _claim(db)
    db.commit()
    real, seen = service.extract_chunks, []

    def probe(stream):
        seen.append(db.in_transaction())
        return real(stream)

    monkeypatch.setattr(service, "extract_chunks", probe)

    assert run_bulk_index_job(db, job, blob_store=blob_store).job.status == "succeeded"
    assert seen == [False]
