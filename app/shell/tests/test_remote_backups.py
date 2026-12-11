"""网盘备份：上传后删本机副本、保留份数只删自己的、失败不丢备份、隔离、定时与 worker（单库和分库）。"""

import os
import subprocess
import sys

import pytest

from app.shell import backups, storage_targets
from app.shell.backups import BackupError, Paths
from app.shell.storage_targets import StorageError
from app.worker.backup_job import enqueue_due_backups
from app.worker.loop import tick
from caps.remotestore import RemoteUnavailable
from caps.remotestore.testing import MemoryRemoteStore
from caps.secrets import derive_key
from domain.accounts import create_account
from domain.backups import list_records
from domain.libraries import create_library
from domain.works import create_work
from infra.db import bind_account, bind_library, new_routed_memory_factory

KEY = derive_key("remote-test-instance-secret", salt="remote-salt", purpose="connections")
PASSPHRASE = "a-long-enough-passphrase"


@pytest.fixture()
def db():
    with new_routed_memory_factory()() as session:
        yield session


@pytest.fixture(autouse=True)
def _no_upload_retry_wait(monkeypatch):
    """上传失败会按 5 秒 × 次数重试；这里的测试只关心「失败后留一份本机副本」，不用真等。"""
    monkeypatch.setattr(backups, "_RETRY_SECONDS", 0)


@pytest.fixture()
def paths(tmp_path, monkeypatch):
    paths = Paths(backups_dir=tmp_path / "backups", blob_root=tmp_path / "blobs", secret_key=KEY,
                  passphrase_key=derive_key("remote-test-instance-secret", salt="pp-salt-12", purpose="backup-passphrases"))
    monkeypatch.setattr(backups, "default_paths", lambda: paths)
    return paths


@pytest.fixture()
def drive(monkeypatch):
    store = MemoryRemoteStore()
    monkeypatch.setattr(storage_targets, "open_store", lambda url, username, password: store)
    return store


def _account(db, name="alice"):
    account = create_account(db, username=name, email=f"{name}@example.org", password="correct-horse-battery")
    bind_account(db, account.id)
    library = create_library(db, owner_account_id=account.id, name="文库")
    bind_library(db, library.id)
    create_work(db, library_id=library.id, title="Paper")
    db.commit()
    return account


def _target(db, account, name="nas", **extra):
    options = {"url": "https://dav.example.org/dav", "username": "u", "password": "p", "folder": "ScholarMind",
               "tiers": {"settings", "library"}, "include_secrets": True, "keep": 2, "frequency": "", "hour": 3,
               "passphrase": PASSPHRASE, **extra}
    target, generated = storage_targets.create_target(db, account.id, name=name, secret_key=KEY, **options)
    db.commit()
    return target, generated


def _local_files(paths, account):
    return list((paths.backups_dir / str(account.id)).glob("*.smb"))


def test_upload_keeps_no_local_copy_and_can_be_imported_back(db, paths, drive):
    account = _account(db)
    target, generated = _target(db, account)
    assert generated is None and not drive.files                      # 探针文件用完删掉了
    record = backups.create_remote_backup(db, account, target.id)
    assert record.storage == "remote" and record.location in drive.files
    assert record.location.startswith("ScholarMind/") and not _local_files(paths, account)
    assert record.has_stored_passphrase and PASSPHRASE.encode() not in drive.files[record.location][0]
    report = backups.import_record(db, account.id, record.id, "", dry_run=True)
    assert report.parts and not list((paths.backups_dir / "_fetch").glob("*"))
    assert b"".join(backups.remote_chunks(db, account.id, record)) == drive.files[record.location][0]


def test_retention_deletes_only_files_it_recorded(db, paths, drive):
    account = _account(db)
    target, _ = _target(db, account, keep=2)
    drive.files["ScholarMind/mine.txt"] = (b"user file", None)
    made = [backups.create_remote_backup(db, account, target.id) for _ in range(4)]
    assert sorted(drive.files) == sorted(["ScholarMind/mine.txt", made[2].location, made[3].location])
    assert [r.id for r in list_records(db, account_id=account.id)] == [made[3].id, made[2].id]


def test_local_rotation_leaves_remote_records_alone(db, paths, drive, monkeypatch):
    monkeypatch.setattr(backups, "KEEP_LOCAL", 1)
    account = _account(db)
    target, _ = _target(db, account)
    remote = backups.create_remote_backup(db, account, target.id)
    for _ in range(2):
        backups.create_backup(db, account, tiers={"settings"}, include_secrets=False)
    records = list_records(db, account_id=account.id)
    assert [r.storage for r in records] == ["local", "remote"] and remote.location in drive.files


def test_failed_upload_keeps_one_local_copy_until_an_upload_succeeds(db, paths, drive, monkeypatch):
    account = _account(db)
    target, _ = _target(db, account)
    working_put = drive.put

    def broken(path, source):
        raise RemoteUnavailable("连不上")

    monkeypatch.setattr(drive, "put", broken)
    for _ in range(3):
        with pytest.raises(BackupError, match="上传失败"):
            backups.create_remote_backup(db, account, target.id)
    [record] = list_records(db, account_id=account.id)
    assert record.storage == "local" and record.summary["upload_error"] == "连不上"
    assert len(_local_files(paths, account)) == 1
    assert storage_targets.get_target(db, account.id, target.id).last_ok is False
    monkeypatch.setattr(drive, "put", working_put)
    backups.create_remote_backup(db, account, target.id)
    assert [r.storage for r in list_records(db, account_id=account.id)] == ["remote"]
    assert not _local_files(paths, account)


def test_delete_removes_the_remote_file_and_survives_a_removed_target(db, paths, drive):
    account = _account(db)
    target, _ = _target(db, account, keep=5)
    first = backups.create_remote_backup(db, account, target.id)
    second = backups.create_remote_backup(db, account, target.id)
    backups.delete_backup(db, account.id, first.id)
    assert list(drive.files) == [second.location]
    storage_targets.remove_target(db, account.id, target.id)
    backups.delete_backup(db, account.id, second.id)
    assert not list_records(db, account_id=account.id) and list(drive.files) == [second.location]


def test_targets_are_private_to_their_account(db, paths, drive):
    alice = _account(db)
    target, _ = _target(db, alice)
    bob = _account(db, "bob")
    assert storage_targets.list_targets(db, bob.id) == []
    with pytest.raises(StorageError):
        storage_targets.get_target(db, bob.id, target.id)


def test_generated_passphrase_is_returned_once_and_private_addresses_are_refused(db, paths, monkeypatch):
    account = _account(db)
    monkeypatch.setattr(storage_targets, "probe", lambda store, folder: None)
    _, generated = _target(db, account, passphrase="", url="http://93.184.216.34/dav")
    assert generated and len(generated) == 29
    for url in ("http://127.0.0.1:8080/dav", "http://169.254.169.254/", "file:///etc"):
        with pytest.raises(StorageError):
            _target(db, account, name=url, url=url)


def test_daily_schedule_runs_through_the_worker(db, paths, drive):
    account = _account(db)
    target, _ = _target(db, account, frequency="daily", hour=8)
    assert (target.frequency, target.hour) == ("daily", 8)
    result = tick(db, wid="test")
    assert result.scheduled == 1 and result.jobs == 1
    assert len(drive.files) == 1 and storage_targets.get_target(db, account.id, target.id).last_ok
    assert enqueue_due_backups(db) == []                              # 今天跑过了


def test_backup_schedule_is_not_exported_as_an_intent_schedule(db, paths, drive):
    account = _account(db)
    _target(db, account, frequency="weekly")
    made = backups.create_backup(db, account, tiers={"settings"}, include_secrets=True)
    assert made.record.summary["tables"].get("schedules", 0) == 0


def test_export_loads_every_table_it_needs_in_a_bare_process():
    """别的测试早把所有表加载了，只有干净进程看得出 worker 会不会少导（曾漏掉聊天记录）。"""
    code = ("from app.shell.migration.account_scope import SPECS; from infra.db import Base; "
            "print([s.table for s in SPECS if s.table not in Base.metadata.tables])")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=os.environ, timeout=60)
    assert done.stdout.strip() == "[]", done.stdout + done.stderr


def test_moving_a_target_to_another_server_needs_the_password_again(db, paths, drive):
    account = _account(db)
    target, _generated = _target(db, account)
    keep = dict(tiers=set(target.tiers), include_secrets=target.include_secrets, keep=target.keep,
                  frequency=target.frequency, hour=target.hour, secret_key=KEY)
    with pytest.raises(StorageError):
        storage_targets.update_target(db, account.id, target.id, url="https://elsewhere.example/dav", **keep)
    moved = storage_targets.update_target(
        db, account.id, target.id, url="https://elsewhere.example/dav", password="new", folder="other", **keep)
    assert (moved.url, moved.folder) == ("https://elsewhere.example/dav", "other")


def test_large_backup_is_split_and_comes_back_whole(db, paths, drive, monkeypatch):
    monkeypatch.setattr(backups, "PART_BYTES", 1000)
    monkeypatch.setattr(backups, "_RETRY_SECONDS", 0)
    account = _account(db)
    target, _ = _target(db, account, keep=1)
    working_put, calls = drive.put, []

    def flaky(path, source):                       # 第一次请求失败，重试能过
        calls.append(path)
        if len(calls) == 1:
            raise RemoteUnavailable("524")
        return working_put(path, source)

    monkeypatch.setattr(drive, "put", flaky)
    seen = []
    record = backups.create_remote_backup(db, account, target.id,
                                          progress=lambda stage, done, total: seen.append((stage, done, total)))
    sent = [done for stage, done, total in seen if stage == "上传"]
    assert sent[-1] == record.size_bytes and max(sent) == record.size_bytes     # 跨分段按整份累计
    names = backups.part_paths(record.location, record.summary["parts"])
    assert len(names) > 2 and sorted(drive.files) == names and names == sorted(names)
    assert all(len(drive.files[n][0]) <= 1000 for n in names)
    whole = b"".join(drive.files[n][0] for n in names)
    assert len(whole) == record.size_bytes == len(b"".join(backups.remote_chunks(db, account.id, record)))
    assert backups.import_record(db, account.id, record.id, "", dry_run=True).parts
    second = backups.create_remote_backup(db, account, target.id)          # 轮换删掉旧的全部分段
    assert sorted(drive.files) == backups.part_paths(second.location, second.summary["parts"])
    backups.delete_backup(db, account.id, second.id)
    assert not drive.files


def test_a_part_that_keeps_failing_leaves_nothing_on_the_drive(db, paths, drive, monkeypatch):
    monkeypatch.setattr(backups, "PART_BYTES", 1000)
    monkeypatch.setattr(backups, "_RETRY_SECONDS", 0)
    account = _account(db)
    target, _ = _target(db, account)
    working_put = drive.put

    def second_part_fails(path, source):
        if ".part0002of" in path:
            raise RemoteUnavailable("524")
        return working_put(path, source)

    monkeypatch.setattr(drive, "put", second_part_fails)
    with pytest.raises(BackupError, match="上传失败"):
        backups.create_remote_backup(db, account, target.id)
    assert not drive.files and len(_local_files(paths, account)) == 1


# ── 备份按勾选的网盘定：统一设置 + 默认备份网盘 ─────────────────────────────

def _shared_target(db, account, name, **extra):
    """不给备份设置 = 跟账号统一的设置走。"""
    target, _ = storage_targets.create_target(
        db, account.id, name=name, url="https://dav.example.org/dav", username="u", password="p",
        folder=f"{name}/backup", passphrase=PASSPHRASE, secret_key=KEY, **extra)
    db.commit()
    return target


def test_shared_settings_apply_to_every_ticked_drive_and_schedules_follow(db, paths, drive):
    account = _account(db)
    first, second = _shared_target(db, account, "a"), _shared_target(db, account, "b")
    assert not first.own_settings and first.tiers == ["library", "settings"] and first.frequency == ""
    storage_targets.set_backup_settings(
        db, account.id, tiers={"library"}, include_secrets=False, keep=3, frequency="daily", hour=5,
        default_target_id=second.id)
    db.commit()
    for t in storage_targets.list_targets(db, account.id):
        assert (t.tiers, t.include_secrets, t.keep, t.frequency, t.hour) == (["library"], False, 3, "daily", 5)
    assert storage_targets.default_backup_target(db, account.id).id == second.id
    assert tick(db, wid="t").scheduled == 2                                  # 两个网盘各排一次


def test_unticking_a_drive_stops_its_schedule_and_manual_backups_but_keeps_the_files(db, paths, drive):
    account = _account(db)
    first, second = _shared_target(db, account, "a"), _shared_target(db, account, "b")
    storage_targets.set_backup_settings(db, account.id, tiers={"settings"}, include_secrets=True, keep=2,
                                        frequency="daily", hour=1, default_target_id=first.id)
    off = storage_targets.set_backup_enabled(db, account.id, first.id, False)
    db.commit()
    assert not off.backup and not off.backup_default
    assert storage_targets.default_backup_target(db, account.id).id == second.id       # 默认自动落到还勾着的
    with pytest.raises(StorageError, match="没有勾选"):
        from app.worker.backup_job import enqueue_remote_backup
        enqueue_remote_backup(db, account_id=account.id, target_id=first.id)
    assert tick(db, wid="t").scheduled == 1
    storage_targets.set_backup_enabled(db, account.id, first.id, True)
    assert storage_targets.get_target(db, account.id, first.id).backup
    assert storage_targets.get_schedule(db, target_kind="backup", target_id=first.id) is not None   # 重新勾上，定时回来


def test_a_default_drive_must_be_ticked(db, paths, drive):
    account = _account(db)
    target = _shared_target(db, account, "a")
    storage_targets.set_backup_enabled(db, account.id, target.id, False)
    with pytest.raises(StorageError, match="不能当默认备份网盘"):
        storage_targets.set_backup_settings(db, account.id, tiers={"settings"}, include_secrets=True, keep=2,
                                            frequency="", hour=3, default_target_id=target.id)
    assert storage_targets.default_backup_target(db, account.id) is None


def test_own_settings_override_and_can_go_back_to_shared(db, paths, drive):
    account = _account(db)
    target = _shared_target(db, account, "a")
    storage_targets.set_backup_settings(db, account.id, tiers={"settings"}, include_secrets=True, keep=5,
                                        frequency="weekly", hour=2, default_target_id=None)
    own = storage_targets.update_target(db, account.id, target.id, tiers={"library", "files"},
                                        include_secrets=False, keep=9, frequency="daily", hour=7,
                                        secret_key=KEY)
    assert own.own_settings and (own.tiers, own.keep, own.frequency, own.hour) == (["files", "library"], 9, "daily", 7)
    storage_targets.set_backup_settings(db, account.id, tiers={"settings"}, include_secrets=True, keep=4,
                                        frequency="", hour=2, default_target_id=None)
    assert storage_targets.get_target(db, account.id, target.id).frequency == "daily"   # 统一设置不改它
    back = storage_targets.use_shared_settings(db, account.id, target.id)
    assert not back.own_settings and (back.tiers, back.keep, back.frequency) == (["settings"], 4, "")


def test_saving_the_connection_does_not_turn_shared_settings_into_own(db, paths, drive):
    account = _account(db)
    target = _shared_target(db, account, "a")
    after = storage_targets.update_target(db, account.id, target.id, password="p2", secret_key=KEY)
    assert not after.own_settings


def test_change_passphrase_only_touches_the_passphrase(db, paths, drive):
    account = _account(db)
    target = _shared_target(db, account, "a")
    storage_targets.change_passphrase(db, account.id, target.id, "another-long-passphrase", secret_key=KEY)
    assert storage_targets.credentials(db, account.id, target.id, secret_key=KEY) == ("p", "another-long-passphrase")
