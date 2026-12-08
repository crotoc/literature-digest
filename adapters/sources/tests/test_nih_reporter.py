import json
from datetime import date

import httpx

from adapters.sources.nih_reporter import API_URL, NihReporterError, search
from caps.bibformats import Person

_FAKE_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731

PROJECT = {
    "appl_id": 10459876,
    "core_project_num": "R01AG012345",
    "project_title": "Microvascular dysfunction in Alzheimer disease",
    "abstract_text": "This project investigates small vessel pathology in AD.",
    "principal_investigators": [{"full_name": "Jane A Doe"}, {"full_name": "John B Smith"}],
    "project_detail_url": "https://reporter.nih.gov/project-details/10459876",
    "organization": {"org_name": "University of Somewhere"},
    "activity_code": "R01",
    "fiscal_year": 2026,
}


def _transport(status_code: int, body: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=body)

    return httpx.MockTransport(handler)


def test_search_parses_project_into_a_grant_record():
    transport = _transport(200, {"results": [PROJECT]})

    results = search("Alzheimer small vessel", transport=transport, resolve=_FAKE_RESOLVE)

    assert len(results) == 1
    source_id, record = results[0]
    assert source_id == "10459876"
    assert record.item_type == "grant"
    assert record.title == "Microvascular dysfunction in Alzheimer disease"
    assert record.authors == (Person(literal="Jane A Doe"), Person(literal="John B Smith"))
    assert record.year == 2026
    assert record.publisher == "University of Somewhere"
    assert record.url == "https://reporter.nih.gov/project-details/10459876"
    assert record.abstract == "This project investigates small vessel pathology in AD."
    assert record.doi is None
    assert record.pmid is None


def test_search_sends_the_query_as_advanced_text_search():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        assert str(request.url) == API_URL
        return httpx.Response(200, json={"results": []})

    search(
        "Alzheimer AND (UPR OR ATF4)", since=date(2026, 1, 1), limit=15,
        transport=httpx.MockTransport(handler), resolve=_FAKE_RESOLVE,
    )

    body = captured["body"]
    assert body["criteria"]["advanced_text_search"]["search_text"] == "Alzheimer AND (UPR OR ATF4)"
    assert body["criteria"]["award_notice_date"] == {"from_date": "2026-01-01"}
    assert body["limit"] == 15


def test_search_raises_on_error_status():
    transport = _transport(500, {"error": "nope"})
    try:
        search("Alzheimer", transport=transport, resolve=_FAKE_RESOLVE)
    except NihReporterError:
        pass
    else:
        raise AssertionError("expected NihReporterError")
