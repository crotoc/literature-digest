import httpx
import pytest

from adapters.sources.tests.pubmed_xml import efetch_xml
from domain.connections import create_connection
from features.connection_setup import (
    WrongKind,
    check_connection,
    create_source_credential,
    delete_source_credential,
    list_source_credentials,
    rotate_secret_value,
)

ACCOUNT = 1

_FAKE_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731

_CROSSREF_OK_MESSAGE = {
    "DOI": "10.1037/0003-066x.59.1.29",
    "type": "journal-article",
    "title": ["A classic paper"],
}

_PUBMED_PROBE_PMID = "30049270"


def _crossref_transport(status_code: int = 200, seen: dict | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.update(dict(request.url.params))
        if status_code == 404:
            return httpx.Response(404, content=b"not found")
        return httpx.Response(status_code, json={"status": "ok", "message": _CROSSREF_OK_MESSAGE})

    return httpx.MockTransport(handler)


def _pubmed_transport(status_code: int = 200, seen: dict | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.update(dict(request.url.params))
        if status_code != 200:
            return httpx.Response(status_code, json={})
        summary = {"uid": _PUBMED_PROBE_PMID, "title": "probe"}
        payload = efetch_xml({_PUBMED_PROBE_PMID: summary})
        return httpx.Response(200, text=payload)

    return httpx.MockTransport(handler)


# ── create_source_credential ──────────────────────────────────────────────


def test_create_pubmed_credential_encrypts_api_key(db):
    connection = create_source_credential(
        db, account_id=ACCOUNT, source="pubmed", name="我的 PubMed", secret_value="secret-123"
    )

    assert connection.config == {"source": "pubmed"}
    assert connection.has_secret is True


# ── list_source_credentials ─────────────────────────────────────────────


def test_list_source_credentials_excludes_other_kinds(db):
    create_source_credential(db, account_id=ACCOUNT, source="crossref", name="Crossref")
    create_connection(db, account_id=ACCOUNT, kind="ai_profile", name="不归这个模块管")

    found = list_source_credentials(db, account_id=ACCOUNT)
    assert [c.name for c in found] == ["Crossref"]


# ── rotate_secret_value ───────────────────────────────────────────────────


def test_rotate_secret_value_on_pubmed_connection(db):
    connection = create_source_credential(db, account_id=ACCOUNT, source="pubmed", name="x")
    assert connection.has_secret is False

    updated = rotate_secret_value(db, connection.id, secret_value="brand-new-key")
    assert updated.has_secret is True


# ── delete / set_default ────────────────────────────────────────────────


def test_delete_source_credential_rejects_wrong_kind(db):
    other = create_connection(db, account_id=ACCOUNT, kind="ai_profile", name="x")

    with pytest.raises(WrongKind):
        delete_source_credential(db, other.id)


# ── check_connection ──────────────────────────────────────────────────────


def test_check_connection_crossref_failure_records_message(db):
    connection = create_source_credential(db, account_id=ACCOUNT, source="crossref", name="x")

    updated = check_connection(
        db, connection.id, transport=_crossref_transport(status_code=404), resolve=_FAKE_RESOLVE
    )

    assert updated.last_check_ok is False
    assert updated.last_check_message


def test_check_connection_pubmed_passes_decrypted_api_key_to_adapter(db):
    connection = create_source_credential(
        db, account_id=ACCOUNT, source="pubmed", name="x", secret_value="my-real-key"
    )
    seen: dict = {}

    updated = check_connection(
        db, connection.id, transport=_pubmed_transport(seen=seen), resolve=_FAKE_RESOLVE
    )

    assert updated.last_check_ok is True
    assert seen.get("api_key") == "my-real-key"
