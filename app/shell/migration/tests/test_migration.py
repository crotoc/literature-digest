import hashlib
import io
import json
import tarfile

import pytest
from sqlalchemy import text

from app.shell.migration import (
    MigrationError,
    TargetNotEmpty,
    export_bundle,
    import_bundle,
    read_manifest,
)
from caps.sealedstream import SealedStreamCorrupt, SealWriter, WeakPassphrase, WrongPassphrase
from caps.secrets import derive_key
from domain.connections import get_decrypted_secret, list_connections
from infra.db import session_for_url

PASS = "a long enough passphrase"
SRC_KEY = derive_key("source-instance-passphrase", salt="source-salt", purpose="connections")
DST_KEY = derive_key("destination-instance-secret", salt="dest-salt-1", purpose="connections")
BLOBS = [b"%PDF-1.4 paper one", b"%PDF-1.4 paper two" * 1000]


def _export(database, blob_root, **kwargs):
    out = io.BytesIO()
    manifest = export_bundle(database=database, blob_root=blob_root, secret_key=SRC_KEY, passphrase=PASS,
                             out=out, app_version="9.9.9", **kwargs)
    return manifest, out.getvalue()


def _import(bundle, database, blob_root, **kwargs):
    return import_bundle(src=io.BytesIO(bundle), passphrase=kwargs.pop("passphrase", PASS), database=database,
                         blob_root=blob_root, secret_key=DST_KEY, **kwargs)


def _secret(database, key):
    with session_for_url(f"sqlite:///{database}") as session:
        [conn] = list_connections(session, account_id=1)
        return conn.name, get_decrypted_secret(session, conn.id, secret_key=key)


def test_full_roundtrip_moves_data_files_and_re_keys_the_credentials(make_instance):
    src_db, src_blobs = make_instance("src", SRC_KEY, blobs=BLOBS)
    manifest, bundle = _export(src_db, src_blobs)
    assert (manifest.blob_count, manifest.secrets_count, manifest.alembic_revision) == (2, 1, "rev_test_head")
    assert manifest.tables["accounts"] == 1

    dst_db, dst_blobs = make_instance("dst", DST_KEY, with_data=False)
    dst_db.unlink()                                                  # 全新环境：还没有库
    report = _import(bundle, dst_db, dst_blobs)
    assert (report.blobs_added, report.blobs_already_present, report.backup_path) == (2, 0, None)
    assert _secret(dst_db, DST_KEY) == ("我的 AI", "sk-SUPER-SECRET")          # 目标实例自己的密钥能解开
    for content in BLOBS:
        digest = hashlib.sha256(content).hexdigest()
        assert (dst_blobs / "sha256" / digest[:2] / digest[2:4] / digest).read_bytes() == content


def test_bundle_contains_no_plaintext_secret_and_no_source_key(make_instance):
    src_db, src_blobs = make_instance("src", SRC_KEY, blobs=BLOBS)
    _manifest, bundle = _export(src_db, src_blobs)
    assert b"sk-SUPER-SECRET" not in bundle and SRC_KEY.encode() not in bundle
    assert b"SQLite format" not in bundle                              # 整个包是密文
    manifest = read_manifest(io.BytesIO(bundle), PASS)
    assert "portable_key" not in manifest.public() and "portable_key" not in repr(manifest)


def test_snapshot_does_not_change_the_live_database_or_leave_temp_files(make_instance, tmp_path):
    src_db, src_blobs = make_instance("src", SRC_KEY)
    before = _secret(src_db, SRC_KEY)
    work = tmp_path / "work"
    work.mkdir()
    _export(src_db, src_blobs, work_dir=work)
    assert _secret(src_db, SRC_KEY) == before and list(work.iterdir()) == []


def test_export_without_blobs_and_weak_passphrase(make_instance):
    src_db, src_blobs = make_instance("src", SRC_KEY, blobs=BLOBS)
    manifest, bundle = _export(src_db, src_blobs, include_blobs=False)
    assert (manifest.includes_blobs, manifest.blob_count) == (False, 0)
    with pytest.raises(WeakPassphrase):
        export_bundle(database=src_db, blob_root=src_blobs, secret_key=SRC_KEY, passphrase="short",
                      out=io.BytesIO(), app_version="1")


def test_wrong_passphrase_and_dry_run_write_nothing(make_instance):
    src_db, src_blobs = make_instance("src", SRC_KEY, blobs=BLOBS)
    _m, bundle = _export(src_db, src_blobs)
    dst_db, dst_blobs = make_instance("dst", DST_KEY, with_data=False)
    dst_db.unlink()
    with pytest.raises(WrongPassphrase):
        _import(bundle, dst_db, dst_blobs, passphrase="not the right passphrase")
    report = _import(bundle, dst_db, dst_blobs, dry_run=True)
    assert report.dry_run and report.manifest.blob_count == 2
    assert not dst_db.exists() and not (dst_blobs / "sha256").exists()


def test_existing_data_needs_force_and_old_db_is_backed_up(make_instance):
    src_db, src_blobs = make_instance("src", SRC_KEY, blobs=BLOBS)
    _m, bundle = _export(src_db, src_blobs)
    dst_db, dst_blobs = make_instance("dst", DST_KEY)                  # 目标里已有账号
    with pytest.raises(TargetNotEmpty):
        _import(bundle, dst_db, dst_blobs)
    assert _import(bundle, dst_db, dst_blobs, dry_run=True).target_has_data
    report = _import(bundle, dst_db, dst_blobs, force=True)
    assert report.backup_path is not None and report.backup_path.exists()
    assert _secret(dst_db, DST_KEY)[1] == "sk-SUPER-SECRET"
    with session_for_url(f"sqlite:///{report.backup_path}") as session:      # 旧库原样在备份里
        assert session.execute(text("select count(*) from accounts")).scalar() == 1


def test_importing_twice_skips_blobs_already_present(make_instance):
    src_db, src_blobs = make_instance("src", SRC_KEY, blobs=BLOBS)
    _m, bundle = _export(src_db, src_blobs)
    dst_db, dst_blobs = make_instance("dst", DST_KEY, with_data=False)
    dst_db.unlink()
    _import(bundle, dst_db, dst_blobs)
    again = _import(bundle, dst_db, dst_blobs, force=True)
    assert (again.blobs_added, again.blobs_already_present) == (0, 2)


def test_truncated_bundle_fails_and_leaves_the_target_untouched(make_instance):
    src_db, src_blobs = make_instance("src", SRC_KEY, blobs=BLOBS)
    _m, bundle = _export(src_db, src_blobs)
    dst_db, dst_blobs = make_instance("dst", DST_KEY)
    before = _secret(dst_db, DST_KEY)
    with pytest.raises((MigrationError, SealedStreamCorrupt)):
        _import(bundle[: len(bundle) // 2], dst_db, dst_blobs, force=True)
    assert _secret(dst_db, DST_KEY) == before
    assert not [p for p in dst_db.parent.iterdir() if p.name.startswith(".import-")]


def test_bundle_from_a_newer_schema_is_refused(make_instance):
    src_db, src_blobs = make_instance("src", SRC_KEY)
    _m, bundle = _export(src_db, src_blobs)
    dst_db, dst_blobs = make_instance("dst", DST_KEY, with_data=False)
    dst_db.unlink()
    with pytest.raises(MigrationError, match="比当前程序新"):
        _import(bundle, dst_db, dst_blobs, known_revisions={"some_older_rev"})
    assert not dst_db.exists()


def _handmade(members: dict[str, bytes], *, manifest_extra=None) -> bytes:
    out = io.BytesIO()
    manifest = {"format": 1, "app_version": "x", "alembic_revision": None, "created_at": "t",
                "includes_blobs": True, "blob_count": 0, "blob_bytes": 0, "db_bytes": 0, "secrets_count": 0,
                "tables": {}, "portable_key": "k"} | (manifest_extra or {})
    with SealWriter(out, PASS) as writer, tarfile.open(fileobj=writer, mode="w|") as tar:
        for name, data in ({"manifest.json": json.dumps(manifest).encode()} | members).items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def test_a_blob_whose_content_does_not_match_its_name_is_rejected(tmp_path):
    digest = hashlib.sha256(b"honest").hexdigest()
    bundle = _handmade({f"blobs/sha256/{digest[:2]}/{digest[2:4]}/{digest}": b"tampered"})
    with pytest.raises(MigrationError, match="摘要"):
        _import(bundle, tmp_path / "x.sqlite3", tmp_path / "blobs")
    assert not (tmp_path / "blobs" / "sha256").exists()


@pytest.mark.parametrize("name", ["../evil", "/etc/passwd", "blobs/sha256/zz/zz/notadigest", "other.txt"])
def test_hostile_member_names_are_rejected(tmp_path, name):
    bundle = _handmade({name: b"x"})
    with pytest.raises(MigrationError):
        _import(bundle, tmp_path / "x.sqlite3", tmp_path / "blobs")


def test_not_a_bundle_and_missing_manifest(tmp_path):
    out = io.BytesIO()
    with SealWriter(out, PASS) as writer, tarfile.open(fileobj=writer, mode="w|") as tar:
        info = tarfile.TarInfo("random.txt")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(MigrationError, match="manifest"):
        read_manifest(io.BytesIO(out.getvalue()), PASS)
