import pytest

from domain.intents import (
    IntentNotFound,
    create_candidate,
    create_discovery_run,
    create_intent,
    create_intent_version,
    delete_intent,
    finish_discovery_run,
    get_intent,
    get_latest_ready_version,
    is_seen,
    list_candidates,
    list_discovery_runs,
    list_intent_versions,
    list_intents,
    mark_seen,
    set_seen_outcome,
    update_intent,
)

ACCOUNT = 1
OTHER_ACCOUNT = 2


def _make_intent(db, **kwargs):
    kwargs.setdefault("account_id", ACCOUNT)
    kwargs.setdefault("name", "肠道菌群与阿尔茨海默病")
    kwargs.setdefault("question_text", "肠道菌群组成变化是否影响阿尔茨海默病进展")
    return create_intent(db, **kwargs)


# ── create_intent / get_intent ────────────────────────────────────────────


def test_create_intent_rejects_duplicate_name_for_same_account(db):
    _make_intent(db, name="重名")
    with pytest.raises(ValueError):
        _make_intent(db, name="重名")


def test_create_intent_allows_same_name_across_different_accounts(db):
    _make_intent(db, account_id=ACCOUNT, name="同名")
    _make_intent(db, account_id=OTHER_ACCOUNT, name="同名")  # 不抛


# ── update_intent ──────────────────────────────────────────────────────────


def test_update_intent_partial_update(db):
    intent = _make_intent(db)
    updated = update_intent(db, intent.id, enabled=False, candidate_limit=20)
    assert updated.enabled is False
    assert updated.candidate_limit == 20
    assert updated.name == intent.name  # 未传的字段不变


def test_create_intent_rejects_unknown_search_kind(db):
    with pytest.raises(ValueError):
        _make_intent(db, search_kinds=("literature", "preprint"))


# ── delete_intent（级联） ───────────────────────────────────────────────────


def test_delete_intent_cascades_everything(db):
    intent = _make_intent(db)
    version = create_intent_version(db, intent_id=intent.id, query_json={"crossref": "q"}, source="ai")
    run = create_discovery_run(db, intent_id=intent.id, intent_version_id=version.id, job_id=1)
    create_candidate(db, discovery_run_id=run.id, intent_id=intent.id, source="crossref", source_id="10.1/x")
    mark_seen(db, intent_id=intent.id, source="crossref", source_id="10.1/x")

    delete_intent(db, intent.id)

    with pytest.raises(IntentNotFound):
        get_intent(db, intent.id)
    assert list_intent_versions(db, intent.id) == []
    assert list_discovery_runs(db, intent_id=intent.id) == []
    assert list_candidates(db, intent_id=intent.id) == []
    assert is_seen(db, intent_id=intent.id, source="crossref", source_id="10.1/x") is False


# ── list_intents ────────────────────────────────────────────────────────────


def test_list_intents_scoped_to_account(db):
    _make_intent(db, account_id=ACCOUNT, name="A")
    _make_intent(db, account_id=OTHER_ACCOUNT, name="B")
    names = [i.name for i in list_intents(db, account_id=ACCOUNT)]
    assert names == ["A"]


# ── intent_versions ─────────────────────────────────────────────────────────


def test_get_latest_ready_version_skips_failed(db):
    intent = _make_intent(db)
    create_intent_version(db, intent_id=intent.id, query_json={"a": 1}, source="ai", status="ready")
    create_intent_version(db, intent_id=intent.id, query_json={}, source="ai", status="failed", error="x")
    latest = get_latest_ready_version(db, intent.id)
    assert latest is not None
    assert latest.query_json == {"a": 1}


# ── discovery_runs ──────────────────────────────────────────────────────────


def test_finish_discovery_run_succeeded(db):
    intent = _make_intent(db)
    version = create_intent_version(db, intent_id=intent.id, query_json={}, source="ai")
    run = create_discovery_run(db, intent_id=intent.id, intent_version_id=version.id, job_id=1)
    finished = finish_discovery_run(db, run.id, status="succeeded", candidate_count=10, new_candidate_count=3)
    assert finished.status == "succeeded"
    assert finished.candidate_count == 10
    assert finished.new_candidate_count == 3
    assert finished.finished_at is not None


# ── candidates + intent_seen ─────────────────────────────────────────────────


def test_mark_seen_idempotent(db):
    intent = _make_intent(db)
    mark_seen(db, intent_id=intent.id, source="crossref", source_id="10.1/x")
    mark_seen(db, intent_id=intent.id, source="crossref", source_id="10.1/x")  # 不抛


def test_seen_is_scoped_per_intent(db):
    intent_a = _make_intent(db, name="A")
    intent_b = _make_intent(db, name="B")
    mark_seen(db, intent_id=intent_a.id, source="crossref", source_id="10.1/x")
    assert is_seen(db, intent_id=intent_b.id, source="crossref", source_id="10.1/x") is False


def test_create_candidate_is_idempotent(db):
    intent = _make_intent(db)
    version = create_intent_version(db, intent_id=intent.id, query_json={}, source="ai")
    run1 = create_discovery_run(db, intent_id=intent.id, intent_version_id=version.id, job_id=1)
    run2 = create_discovery_run(db, intent_id=intent.id, intent_version_id=version.id, job_id=2)
    first = create_candidate(
        db, discovery_run_id=run1.id, intent_id=intent.id, source="crossref", source_id="x"
    )
    second = create_candidate(
        db, discovery_run_id=run2.id, intent_id=intent.id, source="crossref", source_id="x"
    )
    assert first.id == second.id
    assert len(list_candidates(db, intent_id=intent.id)) == 1


def test_set_seen_outcome_requires_mark_seen_first(db):
    intent = _make_intent(db)
    with pytest.raises(ValueError):
        set_seen_outcome(
            db, intent_id=intent.id, source="crossref", source_id="never-seen", outcome="imported"
        )
