"""备份与迁移的 app 层编排：口令生成/存档/查看限速、暂存上传→预览→导入、保留份数。"""

import io

import pytest

from app.shell import backups
from app.shell.backups import BackupError, BadPassword, Paths, RevealLocked
from caps.secrets import derive_key
from domain.accounts import create_account
from domain.backups import get_record, list_records
from domain.connections import create_connection, get_decrypted_secret, list_connections
from domain.libraries import create_library, list_libraries_for_account
from domain.works import create_work, list_works
from infra.db import new_memory_session

SRC_KEY = derive_key("source-instance-passphrase", salt="source-salt", purpose="connections")
PASSWORD = "correct-horse-battery-staple"


@pytest.fixture()
def db():
    session = new_memory_session()
    yield session
    session.close()


@pytest.fixture()
def paths(tmp_path):
    return Paths(backups_dir=tmp_path / "backups", blob_root=tmp_path / "blobs", secret_key=SRC_KEY,
                 passphrase_key=derive_key("another-instance-passphrase", salt="pp-salt-1", purpose="backup-passphrases"))


def _account(db, name="alice"):
    account = create_account(db, username=name, email=f"{name}@example.org", password=PASSWORD)
    db.commit()
    return account


def _with_data(db, account):
    create_connection(db, account_id=account.id, kind="ai_profile", name="AI", config={}, secret_plain="sk-1",
                      secret_key=SRC_KEY)
    library = create_library(db, owner_account_id=account.id, name="文库")
    create_work(db, library_id=library.id, title="Paper")
    db.commit()


def test_system_generated_passphrase_is_stored_encrypted_and_shown_once(db, paths):
    account = _account(db)
    created = backups.create_backup(db, account, tiers={"settings"}, include_secrets=True, paths=paths)
    db.commit()
    assert created.passphrase and len(created.passphrase) == 29 and created.record.has_stored_passphrase
    path = backups.local_file(created.record, paths=paths)
    assert path.stat().st_mode & 0o777 == 0o600 and created.passphrase.encode() not in path.read_bytes()
    row = get_record(db, account_id=account.id, record_id=created.record.id)
    assert row.summary["passphrase_managed_by"] == "system"


def test_user_supplied_passphrase_is_not_kept(db, paths):
    account = _account(db)
    created = backups.create_backup(db, account, tiers={"settings"}, include_secrets=False,
                                    passphrase="my own long passphrase", paths=paths)
    assert created.passphrase is None and not created.record.has_stored_passphrase
    assert backups.reveal(db, account, created.record.id, PASSWORD, paths=paths) is None


def test_reveal_needs_the_login_password_and_locks_after_repeated_failures(db, paths):
    account = _account(db)
    created = backups.create_backup(db, account, tiers={"settings"}, include_secrets=False, paths=paths)
    db.commit()
    assert backups.reveal(db, account, created.record.id, PASSWORD, paths=paths) == created.passphrase
    for left in (4, 3, 2, 1):
        with pytest.raises(BadPassword) as bad:
            backups.reveal(db, account, created.record.id, "wrong-password-x", paths=paths)
        assert bad.value.remaining == left
    with pytest.raises(RevealLocked):                              # 第 5 次输错：刚好被锁
        backups.reveal(db, account, created.record.id, "wrong-password-x", paths=paths)
    with pytest.raises(RevealLocked):                              # 锁定期间连对的密码也不行
        backups.reveal(db, account, created.record.id, PASSWORD, paths=paths)


def test_other_accounts_cannot_see_or_reveal(db, paths):
    alice, bob = _account(db), _account(db, "bob")
    created = backups.create_backup(db, alice, tiers={"settings"}, include_secrets=False, paths=paths)
    db.commit()
    from domain.backups import BackupNotFound
    with pytest.raises(BackupNotFound):
        backups.reveal(db, bob, created.record.id, PASSWORD, paths=paths)
    assert list_records(db, account_id=bob.id) == []


def test_upload_preview_then_import_into_another_account_with_a_different_key(db, paths, tmp_path):
    src, dst = _account(db), _account(db, "bob")
    _with_data(db, src)
    created = backups.create_backup(db, src, tiers={"settings", "library"}, include_secrets=True, paths=paths)
    db.commit()
    data = backups.local_file(created.record, paths=paths).read_bytes()
    new_key = derive_key("destination-instance-secret", salt="dest-salt-1", purpose="connections")
    dst_paths = Paths(paths.backups_dir, tmp_path / "dstblobs", new_key, paths.passphrase_key)
    token = backups.stage_upload(dst.id, io.BytesIO(data), paths=dst_paths)
    assert backups.describe_upload(dst.id, token, created.passphrase, paths=dst_paths).kind == "account"
    preview = backups.import_staged(db, dst.id, token, created.passphrase, dry_run=True, paths=dst_paths)
    assert preview.dry_run and list_libraries_for_account(db, dst.id) == []
    done = backups.import_staged(db, dst.id, token, created.passphrase, dry_run=False, paths=dst_paths)
    assert done.tables["works"].exported_or_added == 1
    [library] = list_libraries_for_account(db, dst.id)
    assert [w.title for w in list_works(db, library_id=library.id)] == ["Paper"]
    [conn] = list_connections(db, account_id=dst.id)
    assert get_decrypted_secret(db, conn.id, secret_key=new_key) == "sk-1"
    with pytest.raises(BackupError):                               # 导入成功后暂存文件已删
        backups.import_staged(db, dst.id, token, created.passphrase, dry_run=True, paths=dst_paths)


def test_bad_tokens_are_refused(db, paths):
    account = _account(db)
    for token in ("", "../../etc/passwd", "z" * 32):
        with pytest.raises(BackupError):
            backups.import_staged(db, account.id, token, "x" * 12, dry_run=True, paths=paths)


def test_only_the_newest_copies_are_kept_and_old_files_are_removed(db, paths, monkeypatch):
    account = _account(db)
    monkeypatch.setattr(backups, "KEEP_LOCAL", 2)
    names = []
    for n in range(4):
        monkeypatch.setattr(backups, "_safe", lambda s, n=n: f"v{n}")
        created = backups.create_backup(db, account, tiers={"settings"}, include_secrets=False, paths=paths)
        names.append(created.record.filename)
    kept = [r.filename for r in list_records(db, account_id=account.id)]
    assert kept == names[:1:-1] or sorted(kept) == sorted(names[2:])
    assert sorted(p.name for p in (paths.backups_dir / str(account.id)).iterdir()) == sorted(kept)


def test_deleting_a_backup_removes_its_file(db, paths):
    account = _account(db)
    created = backups.create_backup(db, account, tiers={"settings"}, include_secrets=False, paths=paths)
    path = backups.local_file(created.record, paths=paths)
    backups.delete_backup(db, account.id, created.record.id, paths=paths)
    assert not path.exists() and list_records(db, account_id=account.id) == []


def test_upload_that_cannot_be_written_leaves_nothing_behind(tmp_path):
    class _Full:
        def read(self, _n):
            raise OSError(28, "No space left on device")

    paths = type("P", (), {"backups_dir": tmp_path})()
    with pytest.raises(backups.BackupError, match="磁盘空间"):
        backups.stage_upload(1, _Full(), paths=paths)
    assert list(tmp_path.rglob("*.smb")) == []


def test_import_only_the_chosen_parts():
    from app.shell.migration.account_scope import choose_parts, describe_parts

    rows = {
        "connections": [{"id": 1, "kind": "ai_profile"}, {"id": 2, "kind": "telegram_destination"}],
        "intents": [{"id": 5}], "schedules": [{"id": 9}],
        "libraries": [{"id": 3}], "works": [{"id": 4}], "attachments": [{"id": 7}],
        "ai_review_templates": [{"id": 11}, {"id": 12}], "ai_review_sections": [{"id": 1, "template_id": 12}],
    }
    assert [p["key"] for p in describe_parts(rows)] == [
        "connections", "push", "templates", "intents", "schedules", "library", "files"]
    kept = choose_parts(rows, {"connections", "library", "schedules"})          # schedules 缺它依赖的 intents
    assert [r["id"] for r in kept["connections"]] == [1]                         # Telegram 没跟进来
    assert "schedules" not in kept and "attachments" not in kept
    assert [r["id"] for r in kept["ai_review_templates"]] == [12]                # 点评用到的模板跟着走

