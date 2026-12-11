"""`cmd=backup*`：按账号备份的 REST 入口。响应里永远没有口令；confirm 闸；预演；文件下载；归属。"""

import pytest

from app.api.v1.tests.helpers import register, setup
from app.shell import backups as service
from caps.secrets import derive_key


@pytest.fixture(autouse=True)
def isolated_paths(tmp_path, monkeypatch):
    paths = service.Paths(
        backups_dir=tmp_path / "backups", blob_root=tmp_path / "blobs",
        secret_key=derive_key("rest-test-instance-secret", salt="rest-salt-1", purpose="connections"),
        passphrase_key=derive_key("rest-test-instance-secret", salt="rest-salt-1", purpose="backup-passphrases"))
    monkeypatch.setattr(service, "default_paths", lambda: paths)


def _post(client, token, **params):
    return client.post("/api/v1/exe", params=params, headers={"X-Api-Key": token})


def _get(client, token, **params):
    return client.get("/api/v1/exe", params=params, headers={"X-Api-Key": token})


def test_backup_response_never_contains_the_passphrase_and_the_record_lists(client, monkeypatch):
    token, _u, _l = setup(client, monkeypatch, username="bk1")
    made = _post(client, token, cmd="backup", tiers="settings", secrets="true")
    body = made.json()["result"]
    assert made.status_code == 200 and body["passphrase"] == "stored" and body["tiers"] == ["settings"]
    assert "口令由系统生成并保存" in body["note"] and "网页" in body["note"]
    listed = _get(client, token, cmd="backups").json()["result"]
    assert [r["id"] for r in listed] == [body["id"]] and listed[0]["include_secrets"] is True


def test_own_passphrase_is_used_but_not_echoed_or_stored(client, monkeypatch):
    token, _u, _l = setup(client, monkeypatch, username="bk2")
    made = _post(client, token, cmd="backup", tiers="settings", passphrase="my own long passphrase")
    assert "my own long passphrase" not in made.text and made.json()["result"]["passphrase"] == "yours"
    assert _post(client, token, cmd="backup", tiers="settings", passphrase="short").status_code == 400


def test_bad_tiers_are_a_400_not_a_crash(client, monkeypatch):
    token, _u, _l = setup(client, monkeypatch, username="bk3")
    assert _post(client, token, cmd="backup", tiers="files").status_code == 400


def test_backup_file_downloads_the_encrypted_bundle_and_is_private(client, monkeypatch):
    token, _u, _l = setup(client, monkeypatch, username="bk4")
    record_id = _post(client, token, cmd="backup", tiers="settings").json()["result"]["id"]
    got = _get(client, token, cmd="backup-file", id=record_id)
    assert got.status_code == 200 and got.content.startswith(b"SMSEAL1\n")
    register(client, username="bk4b", email="bk4b@example.org")
    from app.api.v1.tests.helpers import api_token
    other = api_token(client)
    assert _get(client, other, cmd="backup-file", id=record_id).status_code == 404
    assert _get(client, other, cmd="backups").json()["result"] == []


def test_import_needs_confirm_and_get_previews_without_writing(client, monkeypatch):
    token, _u, _l = setup(client, monkeypatch, username="bk5")
    record_id = _post(client, token, cmd="backup", tiers="settings").json()["result"]["id"]
    refused = _post(client, token, cmd="backup-import", id=record_id)
    assert refused.status_code in (400, 409, 422)
    preview = _get(client, token, cmd="backup-import", id=record_id)
    assert preview.status_code == 200 and preview.json()["result"]["dry_run"] is True
    done = _post(client, token, cmd="backup-import", id=record_id, confirm="true")
    assert done.status_code == 200 and done.json()["result"]["dry_run"] is False


def test_rm_needs_confirm_then_removes_file_and_record(client, monkeypatch):
    token, _u, _l = setup(client, monkeypatch, username="bk6")
    record_id = _post(client, token, cmd="backup", tiers="settings").json()["result"]["id"]
    assert _post(client, token, cmd="backup-rm", id=record_id).status_code in (400, 409, 422)
    assert _post(client, token, cmd="backup-rm", id=record_id, confirm="true").status_code == 200
    assert _get(client, token, cmd="backups").json()["result"] == []
    assert _post(client, token, cmd="backup-rm", id=record_id, confirm="true").status_code == 404
