"""分库整实例包：搬过去能用、凭据换成目标实例的密钥、不覆盖已有数据。"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile

import pytest
from cryptography.fernet import Fernet

from app.shell.migration import MigrationError, TargetNotEmpty, read_manifest
from app.shell.migration.split_bundle import export_split_bundle, import_split_bundle
from caps.sealedstream import SealedStreamCorrupt, SealWriter
from domain.accounts import create_account
from domain.connections import create_connection, get_decrypted_secret
from domain.libraries import create_library
from domain.works import create_work, list_works
from infra import db as infra_db

PHRASE = "a-long-enough-passphrase"
OLD_KEY, NEW_KEY = Fernet.generate_key().decode(), Fernet.generate_key().decode()


def _instance(root, *names):
    engines, factory = infra_db.open_tenant_directory(root)
    for name in names:
        with factory() as db:
            account = create_account(db, username=name, email=f"{name}@x.org", password="correct-horse-battery")
            library = create_library(db, owner_account_id=account.id, name=name)
            infra_db.bind_account(db, account.id)
            infra_db.bind_library(db, library.id)
            create_work(db, library_id=library.id, title=f"{name} 的文献")
            create_connection(db, account_id=account.id, kind="source_credential", name="k",
                              config={"source": "pubmed"}, secret_plain=f"secret-of-{name}", secret_key=OLD_KEY)
            db.commit()
    engines.dispose()


def _export(root, blobs):
    out = io.BytesIO()
    export_split_bundle(data_root=root, blob_root=blobs, secret_key=OLD_KEY, passphrase=PHRASE,
                        out=out, app_version="test")
    return out.getvalue()


def test_the_whole_instance_moves_and_secrets_use_the_new_key(tmp_path):
    _instance(tmp_path / "old", "amy", "bob")
    bundle = _export(tmp_path / "old", tmp_path / "blobs")
    assert b"secret-of-amy" not in bundle and "的文献".encode() not in bundle      # 整包是加密的

    report = import_split_bundle(src=io.BytesIO(bundle), passphrase=PHRASE, data_root=tmp_path / "new",
                                 blob_root=tmp_path / "blobs2", secret_key=NEW_KEY)
    assert report.manifest.secrets_count == 2 and report.manifest.tables["works"] == 2
    engines, factory = infra_db.open_tenant_directory(tmp_path / "new")
    with factory() as db:
        infra_db.bind_account(db, 2)
        infra_db.bind_library(db, 2)
        assert [w.title for w in list_works(db, library_id=2)] == ["bob 的文献"]
        from domain.connections import list_connections
        [connection] = list_connections(db, account_id=2)
        assert get_decrypted_secret(db, connection.id, secret_key=NEW_KEY) == "secret-of-bob"
    engines.dispose()


def test_existing_data_is_kept_unless_forced_and_then_backed_up(tmp_path):
    _instance(tmp_path / "old", "amy")
    _instance(tmp_path / "new", "zoe")
    bundle = _export(tmp_path / "old", tmp_path / "blobs")
    kwargs = {"passphrase": PHRASE, "data_root": tmp_path / "new", "blob_root": tmp_path / "b2",
              "secret_key": NEW_KEY}
    with pytest.raises(TargetNotEmpty):
        import_split_bundle(src=io.BytesIO(bundle), **kwargs)
    report = import_split_bundle(src=io.BytesIO(bundle), force=True, **kwargs)
    assert (report.backup_path / "control.sqlite3").is_file() and (report.backup_path / "accounts").is_dir()


def _try_import(bundle, tmp_path, **kwargs):
    return import_split_bundle(src=io.BytesIO(bundle), passphrase=kwargs.pop("passphrase", PHRASE),
                               data_root=tmp_path / "target", blob_root=tmp_path / "target-blobs",
                               secret_key=NEW_KEY, **kwargs)


def _handmade(members: dict[str, bytes], *, manifest: bool = True) -> bytes:
    out = io.BytesIO()
    head = {"format": 1, "app_version": "x", "alembic_revision": None, "created_at": "t", "includes_blobs": True,
            "blob_count": 0, "blob_bytes": 0, "db_bytes": 0, "secrets_count": 0, "tables": {}, "portable_key": "k",
            "layout": "split"}
    with SealWriter(out, PHRASE) as writer, tarfile.open(fileobj=writer, mode="w|") as tar:
        entries = ({"manifest.json": json.dumps(head).encode()} if manifest else {}) | members
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def test_truncated_or_wrongly_unlocked_bundle_writes_nothing(tmp_path):
    _instance(tmp_path / "old", "amy")
    bundle = _export(tmp_path / "old", tmp_path / "blobs")
    with pytest.raises((MigrationError, SealedStreamCorrupt)):
        _try_import(bundle[: len(bundle) // 2], tmp_path)
    with pytest.raises(Exception, match="口令|解不开"):
        _try_import(bundle, tmp_path, passphrase="a different long passphrase")
    assert not (tmp_path / "target" / "control.sqlite3").exists()
    assert not list((tmp_path / "target").glob(".import-*"))


@pytest.mark.parametrize("name", ["../evil", "/etc/passwd", "blobs/sha256/zz/zz/notadigest", "other.txt"])
def test_hostile_member_names_are_rejected(tmp_path, name):
    with pytest.raises(MigrationError, match="不认识"):
        _try_import(_handmade({name: b"x"}), tmp_path)


def test_a_blob_whose_content_does_not_match_its_name_is_rejected(tmp_path):
    digest = hashlib.sha256(b"honest").hexdigest()
    with pytest.raises(MigrationError, match="摘要"):
        _try_import(_handmade({f"blobs/sha256/{digest[:2]}/{digest[2:4]}/{digest}": b"tampered"}), tmp_path)
    assert not (tmp_path / "target-blobs" / "sha256").exists()


def test_a_file_without_a_manifest_is_not_a_bundle():
    with pytest.raises(MigrationError, match="manifest"):
        read_manifest(io.BytesIO(_handmade({"random.txt": b"x"}, manifest=False)), PHRASE)
