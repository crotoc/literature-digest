import httpx
import pytest

from adapters.sources.tests.pubmed_xml import efetch_xml
from domain.intents import (
    create_intent,
    create_intent_version,
    is_seen,
    list_candidates,
)
from domain.libraries import create_library
from domain.works import add_identifier, create_work
from features.discovery import IntentDisabled, run_discovery

_FAKE_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731

ACCOUNT = 1


def _crossref_message(doi: str, title: str = "A paper") -> dict:
    return {
        "DOI": doi,
        "type": "journal-article",
        "title": [title],
        "author": [{"family": "Doe", "given": "Jane"}],
        "container-title": ["Nature"],
        "published-print": {"date-parts": [[2026, 1, 1]]},
        "URL": f"https://doi.org/{doi}",
    }


def _pubmed_summary(pmid: str, title: str = "A pubmed paper") -> dict:
    return {
        "uid": pmid,
        "title": title,
        "authors": [{"name": "Smith JA"}],
        "pubdate": "2026 Jan 1",
        "fulljournalname": "The Lancet",
    }


def _combined_transport(
    crossref_items: list[dict] | None = None,
    pubmed_idlist: list[str] | None = None,
    pubmed_summaries: dict[str, dict] | None = None,
    crossref_status: int = 200,
    pubmed_esearch_status: int = 200,
    reporter_projects: list[dict] | None = None,
    reporter_status: int = 200,
):
    crossref_items = crossref_items or []
    pubmed_idlist = pubmed_idlist or []
    pubmed_summaries = pubmed_summaries or {}
    reporter_projects = reporter_projects or []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.crossref.org" in url:
            if crossref_status >= 400:
                return httpx.Response(crossref_status, json={"error": "nope"})
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "message": {"items": crossref_items, "total-results": len(crossref_items)},
                },
            )
        if "esearch.fcgi" in url:
            if pubmed_esearch_status >= 400:
                return httpx.Response(pubmed_esearch_status, json={"error": "nope"})
            return httpx.Response(200, json={"esearchresult": {"idlist": pubmed_idlist}})
        if "efetch.fcgi" in url:
            return httpx.Response(200, text=efetch_xml(pubmed_summaries))
        if "api.reporter.nih.gov" in url:
            if reporter_status >= 400:
                return httpx.Response(reporter_status, json={"error": "nope"})
            return httpx.Response(200, json={"results": reporter_projects})
        raise AssertionError(f"unexpected url: {url}")

    return httpx.MockTransport(handler)


def test_run_discovery_creates_new_candidates_from_both_sources(db, intent_id):
    transport = _combined_transport(
        crossref_items=[_crossref_message("10.1/aaa")],
        pubmed_idlist=["111"],
        pubmed_summaries={"111": _pubmed_summary("111")},
    )

    run = run_discovery(
        db, account_id=ACCOUNT, intent_id=intent_id, transport=transport, resolve=_FAKE_RESOLVE
    )

    assert run.status == "succeeded"
    assert run.candidate_count == 2
    assert run.new_candidate_count == 2

    candidates = list_candidates(db, intent_id=intent_id)
    sources = {(c.source, c.source_id) for c in candidates}
    assert sources == {("crossref", "10.1/aaa"), ("pubmed", "111")}


def test_run_discovery_second_round_skips_already_seen_results(db, intent_id):
    transport = _combined_transport(crossref_items=[_crossref_message("10.1/aaa")])

    run_discovery(db, account_id=ACCOUNT, intent_id=intent_id, transport=transport, resolve=_FAKE_RESOLVE)
    second = run_discovery(
        db, account_id=ACCOUNT, intent_id=intent_id, transport=transport, resolve=_FAKE_RESOLVE
    )

    assert second.status == "succeeded"
    assert second.candidate_count == 1
    assert second.new_candidate_count == 0
    assert len(list_candidates(db, intent_id=intent_id)) == 1


def test_run_discovery_skips_candidates_already_in_a_library(db, intent_id):
    library = create_library(db, owner_account_id=ACCOUNT, name="我的库")
    work = create_work(db, library_id=library.id, title="已经收藏过的论文")
    add_identifier(db, library_id=library.id, work_id=work.id, scheme="doi", value="10.1/already-have")

    transport = _combined_transport(
        crossref_items=[_crossref_message("10.1/already-have")],
        pubmed_idlist=["222"],
        pubmed_summaries={"222": _pubmed_summary("222")},
    )

    run = run_discovery(
        db, account_id=ACCOUNT, intent_id=intent_id, transport=transport, resolve=_FAKE_RESOLVE
    )

    assert run.candidate_count == 2
    assert run.new_candidate_count == 1
    candidates = list_candidates(db, intent_id=intent_id)
    assert [(c.source, c.source_id) for c in candidates] == [("pubmed", "222")]
    # 已经在库里的那条也应该被标记成"见过"，下一轮不会再查一遍 domain.works
    assert is_seen(db, intent_id=intent_id, source="crossref", source_id="10.1/already-have")


# ── search_kinds：literature + grant ──────────────────────────────────────


def _intent_with_kinds(db, *, kinds, name="多类型意图"):
    intent = create_intent(
        db, account_id=ACCOUNT, name=name, question_text="问题", search_kinds=kinds,
    )
    create_intent_version(db, intent_id=intent.id, query_json={"query": "x"}, source="ai", model="m")
    return intent.id


def test_run_discovery_grant_failure_does_not_block_literature(db):
    """★ 用户 2026-11-29 要求"按搜索类型独立成败"——grant 这一种报错，
    literature 该拿到的候选照常入库，整次运行仍然是 succeeded，只是
    `error` 字段留一句备注。"""
    intent_id = _intent_with_kinds(db, kinds=("literature", "grant"))
    transport = _combined_transport(
        crossref_items=[_crossref_message("10.1/aaa")], reporter_status=500,
    )

    run = run_discovery(db, account_id=ACCOUNT, intent_id=intent_id, transport=transport, resolve=_FAKE_RESOLVE)

    assert run.status == "succeeded"
    assert run.error and "grant" in run.error
    candidates = list_candidates(db, intent_id=intent_id)
    assert [(c.source, c.source_id) for c in candidates] == [("crossref", "10.1/aaa")]


def test_run_discovery_fails_only_when_every_enabled_kind_fails(db):
    intent_id = _intent_with_kinds(db, kinds=("literature", "grant"))
    transport = _combined_transport(crossref_status=500, reporter_status=500)

    run = run_discovery(db, account_id=ACCOUNT, intent_id=intent_id, transport=transport, resolve=_FAKE_RESOLVE)

    assert run.status == "failed"
    assert run.error and "literature" in run.error and "grant" in run.error
    assert run.candidate_count == 0


def test_run_discovery_does_not_persist_a_run_on_pre_flight_failure(db, intent_id):
    from domain.intents import list_discovery_runs, update_intent

    update_intent(db, intent_id, enabled=False)
    with pytest.raises(IntentDisabled):
        run_discovery(db, account_id=ACCOUNT, intent_id=intent_id)

    assert list_discovery_runs(db, intent_id=intent_id) == []


# `run_due_intents` 搬到了 `app/worker/intent_pipeline.enqueue_due_intents`
# （2026-11-27，intent-pipeline-rebuild）——它现在要排队而不是同步跑完，测试
# 跟着搬到 `app/worker/tests/test_intent_pipeline.py`。
