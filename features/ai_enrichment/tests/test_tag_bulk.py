import json

import httpx
import pytest

from domain.ai_tag_templates import create_template as create_tag_template
from domain.connections import ConnectionNotFound
from domain.jobs import TERMINAL_STATUSES, claim_next_job, get_job, list_child_jobs, list_jobs
from domain.libraries import create_library
from domain.tags import list_tags_for_work
from domain.works import create_work
from features.ai_enrichment import (
    JOB_KIND_BULK_TAG,
    create_ai_profile,
    enqueue_bulk_tag,
    run_bulk_tag_job,
)

ACCOUNT = 1
API_KEY = "sk-test"
_FAKE_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731


def _openai_transport(payload: dict):
    content = json.dumps(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def _profile(db):
    return create_ai_profile(
        db, account_id=ACCOUNT, provider="openai_compat", name="p", model="gpt-4o-mini", api_key=API_KEY
    )


def _tag_template(db, name, instruction="按主题打标签", **kwargs):
    return create_tag_template(db, account_id=ACCOUNT, name=name, instruction=instruction, **kwargs)


def _claim(db):
    claimed = claim_next_job(db, kinds=[JOB_KIND_BULK_TAG], worker_id="test-worker", lease_seconds=600)
    assert claimed is not None, "排了队却抢不到——是不是 kind 写错了"
    return claimed


def test_enqueueing_only_queues_and_tags_nothing(db, library_id):
    work_id = create_work(db, library_id=library_id, title="A").id
    _tag_template(db, "甲")
    profile = _profile(db)

    job = enqueue_bulk_tag(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id], connection_id=profile.id,
    )

    assert job.status == "queued"
    assert job.counts == {"total": 1, "done": 0, "failed": 0}
    assert list_child_jobs(db, job.id) == []
    assert list_tags_for_work(db, work_id) == []


def test_the_payload_carries_everything_the_worker_needs(db, library_id):
    work_id = create_work(db, library_id=library_id, title="A").id
    _tag_template(db, "甲")
    profile = _profile(db)

    queued = enqueue_bulk_tag(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id],
        connection_id=profile.id, period="2026-11",
    )
    assert queued.payload == {
        "work_ids": [work_id], "connection_id": profile.id, "period": "2026-11",
    }

    _claim(db)
    fresh = get_job(db, queued.id)
    result = run_bulk_tag_job(
        db, fresh, transport=_openai_transport({"tags": ["x"]}), resolve=_FAKE_RESOLVE,
    )
    assert result.job.status == "succeeded"
    assert {t.name for t in list_tags_for_work(db, work_id)} == {"x"}


def test_the_payload_never_holds_the_api_key(db, library_id):
    work_id = create_work(db, library_id=library_id, title="A").id
    _tag_template(db, "甲")
    profile = _profile(db)

    job = enqueue_bulk_tag(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id], connection_id=profile.id,
    )
    blob = repr(job.payload)
    assert API_KEY not in blob
    assert "api_key" not in blob and "key" not in blob


def test_bulk_tag_creates_one_child_job_per_work_even_on_success(db, library_id):
    w1 = create_work(db, library_id=library_id, title="A").id
    w2 = create_work(db, library_id=library_id, title="B").id
    _tag_template(db, "甲")
    profile = _profile(db)

    enqueue_bulk_tag(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[w1, w2],
        connection_id=profile.id, period="2026-11",
    )
    result = run_bulk_tag_job(
        db, _claim(db), transport=_openai_transport({"tags": ["t1"]}), resolve=_FAKE_RESOLVE,
    )

    assert result.job.status == "succeeded"
    assert result.job.counts == {"total": 2, "done": 2, "failed": 0}
    children = list_child_jobs(db, result.job.id)
    assert len(children) == 2
    assert {c.status for c in children} == {"succeeded"}


def test_bulk_tag_isolates_per_item_failure(db, library_id):
    good = create_work(db, library_id=library_id, title="good").id
    other_library_id = create_library(db, owner_account_id=ACCOUNT, name="另一个库").id
    bad = create_work(db, library_id=other_library_id, title="bad - 不属于这个库").id
    _tag_template(db, "甲")
    profile = _profile(db)

    enqueue_bulk_tag(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[good, bad],
        connection_id=profile.id, period="2026-11",
    )
    result = run_bulk_tag_job(
        db, _claim(db), transport=_openai_transport({"tags": ["x"]}), resolve=_FAKE_RESOLVE,
    )

    assert result.job.status == "failed"
    assert result.job.counts == {"total": 2, "done": 1, "failed": 1}
    assert {o.work_id: o.status for o in result.outcomes} == {good: "done", bad: "failed"}
    failed_children = [c for c in list_child_jobs(db, result.job.id) if c.status == "failed"]
    assert len(failed_children) == 1
    assert "不属于这个库" in failed_children[0].reason


def test_the_handler_finishes_the_parent_job_itself(db, library_id):
    bad = create_work(db, library_id=library_id, title="A").id
    _tag_template(db, "甲")
    profile = _profile(db)

    enqueue_bulk_tag(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[bad], connection_id=profile.id,
    )
    claimed = _claim(db)
    result = run_bulk_tag_job(
        db, claimed, transport=_openai_transport("这不是合法 JSON"), resolve=_FAKE_RESOLVE,
    )
    assert result.job.status in TERMINAL_STATUSES
    assert get_job(db, claimed.id).status == result.job.status


def test_enqueue_rejects_missing_profile_before_creating_any_job(db, library_id):
    work_id = create_work(db, library_id=library_id, title="A").id

    with pytest.raises(ConnectionNotFound):
        enqueue_bulk_tag(
            db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id], connection_id=999999,
        )

    assert list_jobs(db, account_id=ACCOUNT) == []


def test_enqueue_rejects_an_empty_selection_of_templates_before_any_job(db, library_id):
    from features.ai_enrichment import AiEnrichmentError

    work_id = create_work(db, library_id=library_id, title="A").id
    _tag_template(db, "有但没选", enabled=False)
    profile = _profile(db)

    with pytest.raises(AiEnrichmentError):
        enqueue_bulk_tag(
            db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id], connection_id=profile.id,
        )

    assert list_jobs(db, account_id=ACCOUNT) == []


def test_enqueue_rejects_an_empty_work_id_list(db, library_id):
    _tag_template(db, "甲")
    profile = _profile(db)

    with pytest.raises(ValueError):
        enqueue_bulk_tag(
            db, account_id=ACCOUNT, library_id=library_id, work_ids=[], connection_id=profile.id,
        )
