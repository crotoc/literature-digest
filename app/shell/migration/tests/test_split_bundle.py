"""分库整实例包：搬过去能用、凭据换成目标实例的密钥、不覆盖已有数据。"""

from __future__ import annotations

import io

import pytest
from cryptography.fernet import Fernet

from app.shell.migration import MigrationError, TargetNotEmpty, import_bundle
from app.shell.migration.split_bundle import export_split_bundle, import_split_bundle
from domain.accounts import create_account
from domain.connections import create_connection, get_decrypted_secret
from domain.libraries import create_library
from domain.works import create_work, list_works
from infra import db as infra_db

PHRASE = "a-long-enough-passphrase"
OLD_KEY, NEW_KEY = Fernet.generate_key().decode(), Fernet.generate_key().decode()


def _factory(root):
    engines = infra_db.TenantEngines(infra_db._open_tenant_file(root))
    return engines, infra_db._routed_sessionmaker(engines)


def _instance(root, *names):
    engines, factory = _factory(root)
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
    engines, factory = _factory(tmp_path / "new")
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


def test_a_split_bundle_is_not_accepted_by_a_single_database_instance(tmp_path):
    _instance(tmp_path / "old", "amy")
    bundle = _export(tmp_path / "old", tmp_path / "blobs")
    with pytest.raises(MigrationError):
        import_bundle(src=io.BytesIO(bundle), passphrase=PHRASE, database=tmp_path / "one.sqlite3",
                      blob_root=tmp_path / "b", secret_key=NEW_KEY)
