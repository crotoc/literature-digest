import httpx
import pytest

from domain.intents import (
    create_intent,
    create_intent_version,
    is_seen,
    list_candidates,
)
from domain.jobs import get_job
from domain.libraries import create_library
from domain.works import add_identifier, create_work
from features.discovery import IntentDisabled, NoReadyQuery, run_discovery
from features.discovery.service import _already_in_library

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


def _reporter_project(appl_id: str, title: str = "A grant") -> dict:
    return {
        "appl_id": appl_id,
        "project_title": title,
        "abstract_text": "An abstract.",
        "principal_investigators": [{"full_name": "Jane Doe"}],
        "project_detail_url": f"https://reporter.nih.gov/project-details/{appl_id}",
        "organization": {"org_name": "Some University"},
        "fiscal_year": 2026,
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
        if "esummary.fcgi" in url:
            payload = {"uids": list(pubmed_summaries.keys()), **pubmed_summaries}
            return httpx.Response(200, json={"result": payload})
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


def test_already_in_library_checks_all_libraries_account_can_see(db, intent_id):
    library = create_library(db, owner_account_id=ACCOUNT, name="第二个库")
    work = create_work(db, library_id=library.id, title="x")
    add_identifier(db, library_id=library.id, work_id=work.id, scheme="pmid", value="333")

    assert _already_in_library(db, account_id=ACCOUNT, source="pubmed", source_id="333") is True
    assert _already_in_library(db, account_id=ACCOUNT, source="pubmed", source_id="999") is False


def test_already_in_library_is_always_false_for_sources_without_an_identifier_scheme(db):
    """`nih_reporter` 没有 doi/pmid 概念——这一层去重对它恒为"没有"，不是
    靠 `_SOURCE_IDENTIFIER_SCHEME[source]` 的 `KeyError` 侥幸绕过去。"""
    assert _already_in_library(db, account_id=ACCOUNT, source="nih_reporter", source_id="123") is False


# ── search_kinds：literature + grant ──────────────────────────────────────


def _intent_with_kinds(db, *, kinds, name="多类型意图"):
    intent = create_intent(
        db, account_id=ACCOUNT, name=name, question_text="问题", search_kinds=kinds,
    )
    create_intent_version(db, intent_id=intent.id, query_json={"query": "x"}, source="ai", model="m")
    return intent.id


def test_run_discovery_creates_grant_candidates_when_kind_enabled(db):
    intent_id = _intent_with_kinds(db, kinds=("literature", "grant"))
    transport = _combined_transport(
        crossref_items=[_crossref_message("10.1/aaa")],
        reporter_projects=[_reporter_project("999")],
    )

    run = run_discovery(db, account_id=ACCOUNT, intent_id=intent_id, transport=transport, resolve=_FAKE_RESOLVE)

    assert run.status == "succeeded"
    assert run.error is None
    candidates = list_candidates(db, intent_id=intent_id)
    sources = {(c.source, c.source_id) for c in candidates}
    assert sources == {("crossref", "10.1/aaa"), ("nih_reporter", "999")}
    grant_candidate = next(c for c in candidates if c.source == "nih_reporter")
    assert grant_candidate.payload["item_type"] == "grant"


def test_run_discovery_only_runs_sources_for_enabled_kinds(db):
    """没开 `grant` 的意图不该打 RePORTER——用一个只认 crossref/pubmed 的
    transport，RePORTER 收到请求就直接报 `AssertionError`（`unexpected
    url`），这条测试本身能跑通就是最直接的证明。"""
    intent_id = _intent_with_kinds(db, kinds=("literature",))
    transport = _combined_transport(crossref_items=[_crossref_message("10.1/aaa")])

    run = run_discovery(db, account_id=ACCOUNT, intent_id=intent_id, transport=transport, resolve=_FAKE_RESOLVE)

    assert run.status == "succeeded"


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


def test_run_discovery_literature_failure_does_not_block_grant(db):
    """反过来也成立——不是靠遍历顺序凑巧对，两个方向都要钉。"""
    intent_id = _intent_with_kinds(db, kinds=("literature", "grant"))
    transport = _combined_transport(crossref_status=500, reporter_projects=[_reporter_project("999")])

    run = run_discovery(db, account_id=ACCOUNT, intent_id=intent_id, transport=transport, resolve=_FAKE_RESOLVE)

    assert run.status == "succeeded"
    assert run.error and "literature" in run.error
    candidates = list_candidates(db, intent_id=intent_id)
    assert [(c.source, c.source_id) for c in candidates] == [("nih_reporter", "999")]


def test_run_discovery_fails_only_when_every_enabled_kind_fails(db):
    intent_id = _intent_with_kinds(db, kinds=("literature", "grant"))
    transport = _combined_transport(crossref_status=500, reporter_status=500)

    run = run_discovery(db, account_id=ACCOUNT, intent_id=intent_id, transport=transport, resolve=_FAKE_RESOLVE)

    assert run.status == "failed"
    assert run.error and "literature" in run.error and "grant" in run.error
    assert run.candidate_count == 0


def test_run_discovery_grant_only_intent_fails_on_reporter_error(db):
    """只挂了 `grant` 一种类型时，RePORTER 报错就是"全部类型都失败"
    ——和多类型时"还有别的类型兜底"是两种局面，不能共用一条判据之外的
    期望。"""
    intent_id = _intent_with_kinds(db, kinds=("grant",))
    transport = _combined_transport(reporter_status=500)

    run = run_discovery(db, account_id=ACCOUNT, intent_id=intent_id, transport=transport, resolve=_FAKE_RESOLVE)

    assert run.status == "failed"


def test_run_discovery_respects_candidate_limit(db):
    intent = create_intent(
        db, account_id=ACCOUNT, name="限量意图", question_text="问题", candidate_limit=1
    )
    create_intent_version(db, intent_id=intent.id, query_json={"query": "x"}, source="ai", model="m")

    transport = _combined_transport(
        crossref_items=[_crossref_message("10.1/one"), _crossref_message("10.1/two")],
    )

    run = run_discovery(
        db, account_id=ACCOUNT, intent_id=intent.id, transport=transport, resolve=_FAKE_RESOLVE
    )

    assert run.new_candidate_count == 1
    assert run.candidate_count == 2


def test_run_discovery_records_failed_run_on_source_error(db, intent_id):
    transport = _combined_transport(crossref_status=500)

    run = run_discovery(
        db, account_id=ACCOUNT, intent_id=intent_id, transport=transport, resolve=_FAKE_RESOLVE
    )

    assert run.status == "failed"
    assert run.error
    assert run.candidate_count == 0
    assert run.new_candidate_count == 0
    assert get_job(db, run.job_id).status == "failed"


def test_run_discovery_raises_intent_disabled(db, intent_id):
    from domain.intents import update_intent

    update_intent(db, intent_id, enabled=False)

    with pytest.raises(IntentDisabled):
        run_discovery(db, account_id=ACCOUNT, intent_id=intent_id)


def test_run_discovery_raises_no_ready_query_without_any_version(db):
    intent = create_intent(db, account_id=ACCOUNT, name="没编译过", question_text="问题")

    with pytest.raises(NoReadyQuery):
        run_discovery(db, account_id=ACCOUNT, intent_id=intent.id)


def test_run_discovery_raises_no_ready_query_when_latest_version_failed(db):
    intent = create_intent(db, account_id=ACCOUNT, name="只有失败版本", question_text="问题")
    create_intent_version(
        db, intent_id=intent.id, query_json={}, source="ai", model="m", status="failed", error="挂了"
    )

    with pytest.raises(NoReadyQuery):
        run_discovery(db, account_id=ACCOUNT, intent_id=intent.id)


def test_run_discovery_does_not_persist_a_run_on_pre_flight_failure(db, intent_id):
    from domain.intents import list_discovery_runs, update_intent

    update_intent(db, intent_id, enabled=False)
    with pytest.raises(IntentDisabled):
        run_discovery(db, account_id=ACCOUNT, intent_id=intent_id)

    assert list_discovery_runs(db, intent_id=intent_id) == []


# `run_due_intents` 搬到了 `app/worker/intent_pipeline.enqueue_due_intents`
# （2026-11-27，intent-pipeline-rebuild）——它现在要排队而不是同步跑完，测试
# 跟着搬到 `app/worker/tests/test_intent_pipeline.py`。
