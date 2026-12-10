"""附件上网盘：路径按命名模板、重名不覆盖、重跑不重传；删除要等所有文库都不用了。"""

import io
import os
import time

import pytest

from app.shell import attachment_sync, blob_cleanup, storage_targets
from caps.bibformats import Person
from caps.blobstore import BlobStore
from caps.remotestore import RemoteUnavailable
from caps.remotestore.testing import MemoryRemoteStore
from caps.secrets import derive_key
from domain.accounts import create_account
from domain.attachments import delete_attachment, list_attachments_for_work
from domain.libraries import create_library
from domain.works import create_work
from infra.db import bind_account, bind_library, new_memory_session_factory, new_routed_memory_factory


def enqueue_due_syncs(*args, **kwargs):
    # app.worker 依赖很多 feature；放函数里导入，别让它们的缺席拖垮整个收集（lint rule 7）
    from app.worker.attachment_job import enqueue_due_syncs as real
    return real(*args, **kwargs)


uploading = pytest.importorskip("features.uploading")
add_naming_template, upload_file = uploading.add_naming_template, uploading.upload_file
LocalFsBackend = pytest.importorskip("adapters.storage.local_fs").LocalFsBackend
KEY = derive_key("sync-test-instance-secret", salt="sync-salt-1", purpose="connections")
PDF = b"%PDF-1.4\n%sync test\n%%EOF"


@pytest.fixture(params=["single", "routed"])
def db(request):
    factory = new_memory_session_factory() if request.param == "single" else new_routed_memory_factory()
    with factory() as session:
        yield session


@pytest.fixture()
def drive(monkeypatch):
    store = MemoryRemoteStore()
    monkeypatch.setattr(storage_targets, "open_store", lambda url, username, password: store)
    return store


@pytest.fixture()
def blobs(tmp_path):
    root = tmp_path / "blobs"
    raw = LocalFsBackend(root=root)
    marks = blob_cleanup.marks_dir(root)
    return BlobStore(blob_cleanup.DeferredDeleteBackend(raw, marks)), raw, marks


def _setup(db):
    account = create_account(db, username="alice", email="a@example.org", password="correct-horse-battery")
    bind_account(db, account.id)
    add_naming_template(db, account_id=account.id, name="A",
                        pattern="[FIRSTAUTHOR:1]/[Authors:1] [year] - [Title]",
                        other_pattern="[FIRSTAUTHOR:1]/[Authors:1] [year] - [Filename]")
    target, _ = storage_targets.create_target(
        db, account.id, name="nas", url="https://dav.example.org", username="u", password="p",
        folder="scholarMind", tiers={"settings"}, include_secrets=False, keep=1, frequency="", hour=3,
        passphrase="a-long-enough-passphrase", secret_key=KEY)
    storage_targets.set_attachments(db, account.id, target.id, True)
    db.commit()
    return account, target


def _paper(db, account, blobs, library_name="文库", content=PDF):
    library = create_library(db, owner_account_id=account.id, name=library_name).id
    bind_library(db, library)
    work = create_work(db, library_id=library, title="A title", year=2026, authors=(Person(family="Wang"),))
    upload_file(db, library_id=library, work_id=work.id, filename="x.pdf", content=content, blob_store=blobs[0],
                naming_template=None)
    db.commit()
    return library, work


def test_paths_follow_the_template_and_nothing_is_overwritten(db, drive, blobs):
    account, _target = _setup(db)
    library, work = _paper(db, account, blobs)
    drive.files["scholarMind/files/文库/W/x.pdf"] = (b"someone else's file", None)
    result = attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    assert (result.uploaded, result.done, result.total, result.failed) == (1, 1, 1, 0)
    bind_library(db, library)
    [attachment] = list_attachments_for_work(db, work.id)
    assert attachment.remote_path == "文库/W/x (1).pdf"          # 相对路径：附件文件夹归网盘设置管
    assert drive.files[f"scholarMind/files/{attachment.remote_path}"][0] == PDF and blobs[0].exists(attachment.digest)
    assert drive.files["scholarMind/files/文库/W/x.pdf"][0] == b"someone else's file"
    again = attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    assert again.uploaded == 0 and len(drive.files) == 2 and enqueue_due_syncs(db) == []


def test_an_identical_file_already_there_is_adopted_and_failures_are_counted(db, drive, blobs, monkeypatch):
    account, _target = _setup(db)
    library, work = _paper(db, account, blobs)
    drive.files["scholarMind/files/文库/W/x.pdf"] = (PDF, None)
    assert attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0]).done == 1
    assert len(drive.files) == 1
    _paper(db, account, blobs, "另一个", content=PDF + b"2")

    def broken(path, source):
        raise RemoteUnavailable("连不上")

    monkeypatch.setattr(drive, "put", broken)
    assert len(enqueue_due_syncs(db, as_of=None)) in (0, 1)
    result = attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    assert (result.failed, result.done, result.total, result.error) == (1, 1, 2, "连不上")


def test_shared_bytes_survive_until_no_library_uses_them(db, blobs):
    store, raw, marks = blobs
    account = create_account(db, username="bob", email="b@example.org", password="correct-horse-battery")
    bind_account(db, account.id)
    first = _paper(db, account, blobs, "甲")
    second = _paper(db, account, blobs, "乙")
    digests = []
    for library, work in (first, second):
        bind_library(db, library)
        [attachment] = list_attachments_for_work(db, work.id)
        digests.append(attachment.digest)
    assert digests[0] == digests[1]

    def drop(library, work):
        bind_library(db, library)
        [attachment] = list_attachments_for_work(db, work.id)
        if delete_attachment(db, attachment.id):          # 只看得见自己这个文库（分库时）
            store.delete(attachment.digest)
        db.commit()

    def sweep():
        for mark in marks.glob("*"):
            os.utime(mark, (time.time() - blob_cleanup.GRACE_SECONDS - 3600,) * 2)
        return blob_cleanup.sweep(db, raw, marks)

    drop(*first)
    assert sweep() == 0 and store.exists(digests[0])
    drop(*second)
    assert blob_cleanup.sweep(db, raw, marks) == 0 and store.exists(digests[0])      # 宽限期内不删
    assert sweep() == 1 and not store.exists(digests[0])
    store.put(io.BytesIO(PDF))
    assert store.exists(digests[0])


def test_changing_the_attachment_folder_moves_files_inside_the_drive_and_keeps_pointers(db, drive, blobs):
    account, target = _setup(db)
    assert target.attachment_folder == "scholarMind/files"
    library, work = _paper(db, account, blobs)
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    [pointer] = [a.remote_path for a in list_attachments_for_work(db, work.id)]
    changed = storage_targets.update_target(
        db, account.id, target.id, tiers={"settings"}, include_secrets=False, keep=1, frequency="", hour=3,
        secret_key=KEY, attachment_folder="other/place")
    db.commit()
    assert (changed.attachment_folder, changed.attachment_from) == ("other/place", "scholarMind/files")
    assert f"scholarMind/files/{pointer}" in drive.files                      # 改设置本身不动文件
    result = attachment_sync.relocate(db, account.id, secret_key=KEY)
    assert (result.moved, result.conflict, result.failed) == (1, 0, 0)
    assert list(drive.files) == [f"other/place/{pointer}"]
    assert [a.remote_path for a in list_attachments_for_work(db, work.id)] == [pointer]      # 指针没变
    assert storage_targets.attachment_target(db, account.id).attachment_from == ""
    assert attachment_sync.relocate(db, account.id, secret_key=KEY) == attachment_sync.MoveResult()


def test_changing_the_folder_twice_remembers_where_the_files_really_are(db, drive, blobs):
    account, target = _setup(db)
    kwargs = dict(tiers={"settings"}, include_secrets=False, keep=1, frequency="", hour=3, secret_key=KEY)
    storage_targets.update_target(db, account.id, target.id, attachment_folder="b", **kwargs)
    again = storage_targets.update_target(db, account.id, target.id, attachment_folder="c", **kwargs)
    assert (again.attachment_folder, again.attachment_from) == ("c", "scholarMind/files")
    back = storage_targets.update_target(db, account.id, target.id, attachment_folder="scholarMind/files", **kwargs)
    assert back.attachment_from == ""                                          # 改回原处：没有要搬的


def test_relocate_is_resumable_and_never_overwrites_a_different_file(db, drive, blobs):
    account, target = _setup(db)
    _paper(db, account, blobs)
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    kwargs = dict(tiers={"settings"}, include_secrets=False, keep=1, frequency="", hour=3, secret_key=KEY)
    storage_targets.update_target(db, account.id, target.id, attachment_folder="new", **kwargs)
    [(old, _)] = drive.files.items()
    drive.files["new/" + old.removeprefix("scholarMind/files/")] = (b"somebody else's", None)
    result = attachment_sync.relocate(db, account.id, secret_key=KEY)
    assert (result.moved, result.conflict) == (0, 1) and old in drive.files             # 没覆盖，也没当成搬完
    assert storage_targets.attachment_target(db, account.id).attachment_from == "scholarMind/files"


def test_verify_restores_files_that_vanished_and_leaves_edited_ones_alone(db, drive, blobs):
    account, target = _setup(db)
    _paper(db, account, blobs)
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    drive.files.clear()
    assert attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0], verify=True).uploaded == 1
    [path] = drive.files
    drive.files[path] = (PDF + b"annotated", None)                                  # 在网盘上批注过：不覆盖
    again = attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0], verify=True)
    assert (again.uploaded, again.changed) == (0, 1) and drive.files[path][0].endswith(b"annotated")


def test_characters_that_proxies_reject_never_reach_the_drive():
    assert attachment_sync.drive_safe("files/a#1/50% off; yes.pdf") == "files/aNo.1/50 pct off, yes.pdf"


def test_tidy_renames_files_on_the_drive_after_the_metadata_changes(db, drive, blobs):
    from domain.works import update_work
    account, _target = _setup(db)
    library, work = _paper(db, account, blobs)
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    bind_library(db, library)
    [before] = list_attachments_for_work(db, work.id)
    assert before.remote_path.startswith("文库/W/")
    update_work(db, work.id, authors=(Person(family="Li"),))
    db.commit()
    result = attachment_sync.tidy(db, account.id, secret_key=KEY)
    assert (result.moved, result.failed) == (1, 0)
    bind_library(db, library)
    [after] = list_attachments_for_work(db, work.id)
    assert after.remote_path.startswith("文库/L/")
    assert f"scholarMind/files/{before.remote_path}" not in drive.files
    assert f"scholarMind/files/{after.remote_path}" in drive.files
    again = attachment_sync.tidy(db, account.id, secret_key=KEY)
    assert (again.moved, again.same) == (0, 1)


def test_tidy_never_overwrites_a_file_it_does_not_own(db, drive, blobs):
    from domain.works import update_work
    account, _target = _setup(db)
    library, work = _paper(db, account, blobs)
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    bind_library(db, library)
    [before] = list_attachments_for_work(db, work.id)
    update_work(db, work.id, authors=(Person(family="Li"),))
    db.commit()
    drive.files["scholarMind/files/文库/L/x.pdf"] = (b"someone else's file", None)
    result = attachment_sync.tidy(db, account.id, secret_key=KEY)
    bind_library(db, library)
    [after] = list_attachments_for_work(db, work.id)
    assert result.moved == 1 and after.remote_path == "文库/L/x (1).pdf"
    assert drive.files["scholarMind/files/文库/L/x.pdf"][0] == b"someone else's file"


def _second_drive(db, account, monkeypatch):
    other = MemoryRemoteStore()
    stores = {"https://other.example.org": other}
    real = storage_targets.open_store
    monkeypatch.setattr(storage_targets, "open_store",
                        lambda url, username, password: stores.get(url) or real(url, username, password))
    target, _ = storage_targets.create_target(
        db, account.id, name="b", url="https://other.example.org", username="u", password="p",
        folder="B", tiers={"settings"}, include_secrets=False, keep=1, frequency="", hour=3,
        passphrase="a-long-enough-passphrase", secret_key=KEY, attachment_folder="B/files")
    db.commit()
    return target, other


def test_migrate_copies_everything_then_switches_and_keeps_the_old_files(db, drive, blobs, monkeypatch):
    account, first = _setup(db)
    library, work = _paper(db, account, blobs)
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    second, other = _second_drive(db, account, monkeypatch)
    result = attachment_sync.migrate(db, account.id, second.id, secret_key=KEY, blob_store=blobs[0])
    assert (result.copied, result.switched) == (1, True)
    assert storage_targets.attachment_target(db, account.id).id == second.id
    [(path, (data, _))] = other.files.items()
    assert path.startswith("B/files/") and data == PDF
    assert any(p.startswith("scholarMind/files/") for p in drive.files)          # 旧网盘上的没删
    again = attachment_sync.migrate  # 已经切过去，再迁回去会重新复制到旧网盘上已有的位置：全是 already
    back = again(db, account.id, first.id, secret_key=KEY, blob_store=blobs[0])
    assert (back.copied, back.already, back.switched) == (0, 1, True)


def test_migrate_does_not_switch_when_something_could_not_be_copied(db, drive, blobs, monkeypatch):
    account, first = _setup(db)
    library, work = _paper(db, account, blobs)
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    second, other = _second_drive(db, account, monkeypatch)
    bind_library(db, library)
    [attachment] = list_attachments_for_work(db, work.id)
    other.files[f"B/files/{attachment.remote_path}"] = (b"different size content!", None)
    result = attachment_sync.migrate(db, account.id, second.id, secret_key=KEY, blob_store=blobs[0])
    assert (result.conflict, result.switched) == (1, False)
    assert storage_targets.attachment_target(db, account.id).id == first.id
    assert other.files[f"B/files/{attachment.remote_path}"][0] == b"different size content!"


def test_migrate_reads_from_the_old_drive_when_the_server_copy_is_gone(db, drive, blobs, monkeypatch):
    from caps.blobstore import key_for
    account, _first = _setup(db)
    library, work = _paper(db, account, blobs)
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    bind_library(db, library)
    [attachment] = list_attachments_for_work(db, work.id)
    blobs[1].delete(key_for(attachment.digest))
    second, other = _second_drive(db, account, monkeypatch)
    result = attachment_sync.migrate(db, account.id, second.id, secret_key=KEY, blob_store=blobs[0])
    assert (result.copied, result.switched) == (1, True)
    assert next(iter(other.files.values()))[0] == PDF


def _synced_one(db, drive, blobs):
    account, _target = _setup(db)
    library, work = _paper(db, account, blobs)
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    bind_library(db, library)
    [attachment] = list_attachments_for_work(db, work.id)
    return account, library, work, attachment


def test_check_index_leaves_good_files_alone(db, drive, blobs):
    account, *_ = _synced_one(db, drive, blobs)
    result = attachment_sync.check_index(db, account.id, secret_key=KEY, blob_store=blobs[0])
    assert (result.total, result.ok, result.refound, result.changed, result.lost) == (1, 1, 0, [], 0)


def test_check_index_finds_a_file_that_was_renamed_on_the_drive(db, drive, blobs):
    account, library, work, attachment = _synced_one(db, drive, blobs)
    old = f"scholarMind/files/{attachment.remote_path}"
    drive.files["scholarMind/files/我自己整理的/随便取的名字.pdf"] = drive.files.pop(old)
    result = attachment_sync.check_index(db, account.id, secret_key=KEY, blob_store=blobs[0])
    assert (result.refound, result.lost, result.missing) == (1, 0, 0)
    bind_library(db, library)
    [after] = list_attachments_for_work(db, work.id)
    assert after.remote_path == "我自己整理的/随便取的名字.pdf"


def test_check_index_does_not_take_a_different_file_of_the_same_size(db, drive, blobs):
    account, library, work, attachment = _synced_one(db, drive, blobs)
    old = f"scholarMind/files/{attachment.remote_path}"
    drive.files.pop(old)
    drive.files["scholarMind/files/别的/another.pdf"] = (b"X" * attachment.size, None)
    result = attachment_sync.check_index(db, account.id, secret_key=KEY, blob_store=blobs[0])
    assert (result.refound, result.missing) == (0, 1)                 # 服务器上还有，同步会重传
    bind_library(db, library)
    assert list_attachments_for_work(db, work.id)[0].remote_path == attachment.remote_path


def test_check_index_reports_a_changed_file_and_only_accepts_when_asked(db, drive, blobs):
    account, library, work, attachment = _synced_one(db, drive, blobs)
    path = f"scholarMind/files/{attachment.remote_path}"
    drive.files[path] = (PDF + b"\n%annotated by another tool", None)
    result = attachment_sync.check_index(db, account.id, secret_key=KEY, blob_store=blobs[0])
    assert result.changed == [attachment.id] and result.accepted == 0
    bind_library(db, library)
    assert list_attachments_for_work(db, work.id)[0].digest == attachment.digest
    accepted = attachment_sync.check_index(db, account.id, secret_key=KEY, blob_store=blobs[0], accept_changed=True)
    assert accepted.accepted == 1
    bind_library(db, library)
    [after] = list_attachments_for_work(db, work.id)
    assert after.digest != attachment.digest and after.size == len(PDF + b"\n%annotated by another tool")
    assert blobs[0].exists(after.digest)


def test_check_index_says_lost_when_neither_side_has_it(db, drive, blobs):
    from caps.blobstore import key_for
    account, library, work, attachment = _synced_one(db, drive, blobs)
    drive.files.pop(f"scholarMind/files/{attachment.remote_path}")
    blobs[1].delete(key_for(attachment.digest))
    result = attachment_sync.check_index(db, account.id, secret_key=KEY, blob_store=blobs[0])
    assert (result.lost, result.missing) == (1, 0)
