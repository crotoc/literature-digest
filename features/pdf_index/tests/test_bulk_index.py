import pytest

from domain.jobs import TERMINAL_STATUSES, claim_next_job, get_job, list_child_jobs, list_jobs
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


def test_bulk_index_creates_one_child_job_per_work_even_on_success(db, library_id, blob_store):
    w1 = create_work(db, library_id=library_id, title="A").id
    w2 = create_work(db, library_id=library_id, title="B").id
    attach_pdf(db, library_id=library_id, work_id=w1, digest=blob_store.put(make_pdf("alpha content")).digest)
    attach_pdf(db, library_id=library_id, work_id=w2, digest=blob_store.put(make_pdf("beta content")).digest)

    enqueue_bulk_index(db, account_id=ACCOUNT, library_id=library_id, work_ids=[w1, w2])
    result = run_bulk_index_job(db, _claim(db), blob_store=blob_store)

    assert result.job.status == "succeeded"
    assert result.job.counts == {"total": 2, "done": 2, "skipped": 0, "failed": 0}
    children = list_child_jobs(db, result.job.id)
    assert len(children) == 2
    assert {c.status for c in children} == {"succeeded"}
    assert len(search_work(db, w1, "alpha")) == 1
    assert len(search_work(db, w2, "beta")) == 1


def test_bulk_index_counts_missing_pdf_as_skipped_not_failed(db, library_id, blob_store):
    with_pdf = create_work(db, library_id=library_id, title="有 PDF").id
    without_pdf = create_work(db, library_id=library_id, title="没有 PDF").id
    attach_pdf(
        db, library_id=library_id, work_id=with_pdf, digest=blob_store.put(make_pdf("alpha content")).digest
    )

    enqueue_bulk_index(db, account_id=ACCOUNT, library_id=library_id, work_ids=[with_pdf, without_pdf])
    result = run_bulk_index_job(db, _claim(db), blob_store=blob_store)

    assert result.job.status == "succeeded"
    assert result.job.counts == {"total": 2, "done": 1, "skipped": 1, "failed": 0}
    assert {o.work_id: o.status for o in result.outcomes} == {with_pdf: "done", without_pdf: "skipped"}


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


def test_the_handler_finishes_the_parent_job_itself(db, library_id, blob_store):
    work_id = create_work(db, library_id=library_id, title="A").id
    attach_pdf(db, library_id=library_id, work_id=work_id, digest=blob_store.put(b"not a pdf").digest)

    enqueue_bulk_index(db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id])
    claimed = _claim(db)
    result = run_bulk_index_job(db, claimed, blob_store=blob_store)

    assert result.job.status in TERMINAL_STATUSES
    assert get_job(db, claimed.id).status == result.job.status


def test_enqueue_rejects_an_empty_work_id_list(db, library_id):
    with pytest.raises(ValueError):
        enqueue_bulk_index(db, account_id=ACCOUNT, library_id=library_id, work_ids=[])

    assert list_jobs(db, account_id=ACCOUNT) == []
