import httpx
import pytest

from adapters.sources.tests.pubmed_xml import efetch_xml
from domain.connections import ConnectionNotFound, create_connection, get_connection
from features.connection_setup import (
    UnknownSource,
    WrongKind,
    check_connection,
    create_source_credential,
    delete_source_credential,
    list_source_credentials,
    list_source_specs,
    rotate_secret_value,
    set_default_source_credential,
    source_spec,
    update_source_credential,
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


def _nih_reporter_transport(status_code: int = 200):
    def handler(request: httpx.Request) -> httpx.Response:
        if status_code != 200:
            return httpx.Response(status_code, json={"error": "nope"})
        return httpx.Response(200, json={"results": [{"appl_id": 1, "project_title": "probe"}]})

    return httpx.MockTransport(handler)


# ── SourceSpec / list_source_specs ──────────────────────────────────────


def test_list_source_specs_covers_all_three_sources():
    specs = {spec.key: spec for spec in list_source_specs()}
    assert set(specs) == {"crossref", "pubmed", "nih_reporter"}
    assert specs["crossref"].plain_field == "mailto"
    assert specs["crossref"].secret_field is None
    assert specs["pubmed"].secret_field == "api_key"
    assert specs["pubmed"].plain_field is None
    assert specs["nih_reporter"].plain_field is None
    assert specs["nih_reporter"].secret_field is None


def test_source_spec_rejects_unknown_source():
    with pytest.raises(UnknownSource):
        source_spec("arxiv")


# ── create_source_credential ──────────────────────────────────────────────


def test_create_crossref_credential_stores_mailto_in_plain_config(db):
    connection = create_source_credential(
        db, account_id=ACCOUNT, source="crossref", name="我的 Crossref", plain_value="me@example.org"
    )

    assert connection.kind == "source_credential"
    assert connection.config == {"source": "crossref", "mailto": "me@example.org"}
    assert connection.has_secret is False


def test_create_pubmed_credential_encrypts_api_key(db):
    connection = create_source_credential(
        db, account_id=ACCOUNT, source="pubmed", name="我的 PubMed", secret_value="secret-123"
    )

    assert connection.config == {"source": "pubmed"}
    assert connection.has_secret is True


def test_create_nih_reporter_credential_needs_no_fields(db):
    """没有凭据可填——登记它纯粹是为了在同一个地方能看到/启停，和"确实
    需要凭据"的另外两个来源形状不一样，但走的是同一套 API。"""
    connection = create_source_credential(db, account_id=ACCOUNT, source="nih_reporter", name="NIH")

    assert connection.config == {"source": "nih_reporter"}
    assert connection.has_secret is False


def test_create_nih_reporter_credential_rejects_plain_value(db):
    with pytest.raises(ValueError):
        create_source_credential(
            db, account_id=ACCOUNT, source="nih_reporter", name="x", plain_value="shouldnt-be-allowed"
        )


def test_create_nih_reporter_credential_rejects_secret_value(db):
    with pytest.raises(ValueError):
        create_source_credential(
            db, account_id=ACCOUNT, source="nih_reporter", name="x", secret_value="shouldnt-be-allowed"
        )


def test_create_crossref_credential_rejects_secret_value(db):
    with pytest.raises(ValueError):
        create_source_credential(
            db, account_id=ACCOUNT, source="crossref", name="x", secret_value="should-not-be-allowed"
        )


def test_create_pubmed_credential_rejects_plain_value(db):
    with pytest.raises(ValueError):
        create_source_credential(db, account_id=ACCOUNT, source="pubmed", name="x", plain_value="a@b.com")


def test_create_source_credential_rejects_unknown_source(db):
    with pytest.raises(UnknownSource):
        create_source_credential(db, account_id=ACCOUNT, source="arxiv", name="x")


# ── list_source_credentials ─────────────────────────────────────────────


def test_list_source_credentials_excludes_other_kinds(db):
    create_source_credential(db, account_id=ACCOUNT, source="crossref", name="Crossref")
    create_connection(db, account_id=ACCOUNT, kind="ai_profile", name="不归这个模块管")

    found = list_source_credentials(db, account_id=ACCOUNT)
    assert [c.name for c in found] == ["Crossref"]


# ── update_source_credential ────────────────────────────────────────────


def test_update_source_credential_changes_plain_value_for_crossref(db):
    connection = create_source_credential(db, account_id=ACCOUNT, source="crossref", name="x")

    updated = update_source_credential(db, connection.id, plain_value="new@example.org")

    assert updated.config["mailto"] == "new@example.org"


def test_update_source_credential_rejects_plain_value_for_pubmed(db):
    connection = create_source_credential(db, account_id=ACCOUNT, source="pubmed", name="x")

    with pytest.raises(ValueError):
        update_source_credential(db, connection.id, plain_value="a@b.com")


def test_update_source_credential_rejects_plain_value_for_nih_reporter(db):
    connection = create_source_credential(db, account_id=ACCOUNT, source="nih_reporter", name="x")

    with pytest.raises(ValueError):
        update_source_credential(db, connection.id, plain_value="whatever")


def test_update_source_credential_rejects_wrong_kind(db):
    other = create_connection(db, account_id=ACCOUNT, kind="ai_profile", name="x")

    with pytest.raises(WrongKind):
        update_source_credential(db, other.id, name="new name")


# ── rotate_secret_value ───────────────────────────────────────────────────


def test_rotate_secret_value_on_pubmed_connection(db):
    connection = create_source_credential(db, account_id=ACCOUNT, source="pubmed", name="x")
    assert connection.has_secret is False

    updated = rotate_secret_value(db, connection.id, secret_value="brand-new-key")
    assert updated.has_secret is True


def test_rotate_secret_value_rejects_crossref_connection(db):
    connection = create_source_credential(db, account_id=ACCOUNT, source="crossref", name="x")

    with pytest.raises(ValueError):
        rotate_secret_value(db, connection.id, secret_value="nope")


def test_rotate_secret_value_rejects_nih_reporter_connection(db):
    connection = create_source_credential(db, account_id=ACCOUNT, source="nih_reporter", name="x")

    with pytest.raises(ValueError):
        rotate_secret_value(db, connection.id, secret_value="nope")


def test_rotate_secret_value_rejects_wrong_kind(db):
    other = create_connection(db, account_id=ACCOUNT, kind="ai_profile", name="x")

    with pytest.raises(WrongKind):
        rotate_secret_value(db, other.id, secret_value="nope")


# ── delete / set_default ────────────────────────────────────────────────


def test_delete_source_credential(db):
    connection = create_source_credential(db, account_id=ACCOUNT, source="crossref", name="x")

    delete_source_credential(db, connection.id)

    with pytest.raises(ConnectionNotFound):
        get_connection(db, connection.id)


def test_delete_source_credential_rejects_wrong_kind(db):
    other = create_connection(db, account_id=ACCOUNT, kind="ai_profile", name="x")

    with pytest.raises(WrongKind):
        delete_source_credential(db, other.id)


def test_set_default_source_credential_demotes_previous_default(db):
    first = create_source_credential(
        db, account_id=ACCOUNT, source="crossref", name="第一个", is_default=True
    )
    second = create_source_credential(db, account_id=ACCOUNT, source="crossref", name="第二个")

    set_default_source_credential(db, second.id)

    assert get_connection(db, first.id).is_default is False
    assert get_connection(db, second.id).is_default is True


# ── check_connection ──────────────────────────────────────────────────────


def test_check_connection_crossref_success_updates_last_check(db):
    connection = create_source_credential(
        db, account_id=ACCOUNT, source="crossref", name="x", plain_value="me@example.org"
    )

    updated = check_connection(db, connection.id, transport=_crossref_transport(), resolve=_FAKE_RESOLVE)

    assert updated.last_check_ok is True
    assert updated.last_checked_at is not None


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


def test_check_connection_pubmed_without_api_key_still_checkable(db):
    connection = create_source_credential(db, account_id=ACCOUNT, source="pubmed", name="x")

    updated = check_connection(db, connection.id, transport=_pubmed_transport(), resolve=_FAKE_RESOLVE)

    assert updated.last_check_ok is True


def test_check_connection_nih_reporter(db):
    """没有凭据可传，`probe_config` 是空字典——`nih_reporter.check()` 本来
    就不读 config 里的任何字段，这里钉住"没有凭据也能测通"。"""
    connection = create_source_credential(db, account_id=ACCOUNT, source="nih_reporter", name="x")

    updated = check_connection(
        db, connection.id, transport=_nih_reporter_transport(), resolve=_FAKE_RESOLVE
    )

    assert updated.last_check_ok is True


def test_check_connection_rejects_wrong_kind(db):
    other = create_connection(db, account_id=ACCOUNT, kind="ai_profile", name="x")

    with pytest.raises(WrongKind):
        check_connection(db, other.id)
