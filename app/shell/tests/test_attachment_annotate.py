# ruff: noqa: F811, F401
"""批注保存：新内容换进附件；网盘上先传临时文件再替换；断在中途能被「检查索引」修好；被别的工具改过不覆盖。"""

import io

import pytest

from app.shell import attachment_annotate, attachment_sync, storage_targets
from app.shell.tests.test_attachment_sync import KEY, PDF, _paper, _setup, blobs, db, drive
from caps.remotestore import RemoteUnavailable
from domain.attachments import list_attachments_for_work
from infra.db import bind_library

ANNOTATED = PDF + b"\n%annotation: highlight on page 1"


def _ready(db, drive, blobs, *, synced=True):
    account, _ = _setup(db)
    library, work = _paper(db, account, blobs)
    if synced:
        attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    bind_library(db, library)
    [attachment] = list_attachments_for_work(db, work.id)
    return account, library, work, attachment


def _save(db, account, attachment, data=ANNOTATED, base=None, blobs=None):
    return attachment_annotate.replace_content(
        db, account.id, attachment.id, io.BytesIO(data), base_digest=base or attachment.digest,
        blob_store=blobs[0], secret_key=KEY)


def test_save_replaces_the_drive_file_and_the_record(db, drive, blobs):
    account, library, work, attachment = _ready(db, drive, blobs)
    saved = _save(db, account, attachment, blobs=blobs)
    assert saved.changed and not saved.warning
    assert saved.attachment.digest != attachment.digest and saved.attachment.size == len(ANNOTATED)
    path = f"scholarMind/files/{attachment.remote_path}"
    assert drive.files[path][0] == ANNOTATED
    assert not [p for p in drive.files if ".part-" in p]            # 临时文件已改回原路径
    assert blobs[0].exists(saved.attachment.digest)
    assert (blobs[1]._root / ".pending-delete" / attachment.digest).exists()   # 旧字节只记账，等 7 天


def test_saving_the_same_content_changes_nothing(db, drive, blobs):
    account, library, work, attachment = _ready(db, drive, blobs)
    saved = _save(db, account, attachment, data=PDF, blobs=blobs)
    assert not saved.changed


def test_a_stale_editor_is_refused(db, drive, blobs):
    account, library, work, attachment = _ready(db, drive, blobs)
    _save(db, account, attachment, blobs=blobs)
    with pytest.raises(attachment_annotate.AnnotateConflict, match="已经变了"):
        _save(db, account, attachment, data=ANNOTATED + b"x", blobs=blobs)      # 还拿着旧摘要


def test_a_file_changed_by_another_tool_is_not_overwritten(db, drive, blobs):
    account, library, work, attachment = _ready(db, drive, blobs)
    path = f"scholarMind/files/{attachment.remote_path}"
    drive.files[path] = (PDF + b"\n%changed elsewhere", None)
    with pytest.raises(attachment_annotate.AnnotateConflict, match="检查索引"):
        _save(db, account, attachment, blobs=blobs)
    assert drive.files[path][0] == PDF + b"\n%changed elsewhere"
    bind_library(db, library)
    assert list_attachments_for_work(db, work.id)[0].digest == attachment.digest


def test_not_a_pdf_is_rejected_and_leaves_nothing_behind(db, drive, blobs):
    account, library, work, attachment = _ready(db, drive, blobs)
    with pytest.raises(attachment_annotate.AnnotateRejected):
        _save(db, account, attachment, data=b"<html>not a pdf</html>", blobs=blobs)
    assert drive.files[f"scholarMind/files/{attachment.remote_path}"][0] == PDF


def test_upload_failure_leaves_the_original_untouched(db, drive, blobs, monkeypatch):
    account, library, work, attachment = _ready(db, drive, blobs)

    def boom(path, source):
        raise RemoteUnavailable("连不上")
    monkeypatch.setattr(drive, "put", boom)
    with pytest.raises(attachment_annotate.AnnotateConflict, match="原文件没有改动"):
        _save(db, account, attachment, blobs=blobs)
    bind_library(db, library)
    assert list_attachments_for_work(db, work.id)[0].digest == attachment.digest
    assert drive.files[f"scholarMind/files/{attachment.remote_path}"][0] == PDF


def test_a_crash_after_the_record_update_is_healed_by_check_index(db, drive, blobs, monkeypatch):
    account, library, work, attachment = _ready(db, drive, blobs)

    def fail(source, target):
        raise RemoteUnavailable("断了")
    monkeypatch.setattr(drive, "move", fail)
    saved = _save(db, account, attachment, blobs=blobs)
    assert saved.changed and "检查索引" in saved.warning
    monkeypatch.undo()
    monkeypatch.setattr(storage_targets, "open_store", lambda url, username, password: drive)
    result = attachment_sync.check_index(db, account.id, secret_key=KEY, blob_store=blobs[0])
    assert result.refound == 1
    bind_library(db, library)
    [after] = list_attachments_for_work(db, work.id)
    assert drive.files[f"scholarMind/files/{after.remote_path}"][0] == ANNOTATED


def test_without_a_drive_only_the_server_copy_is_replaced(db, drive, blobs):
    account, library, work, attachment = _ready(db, drive, blobs, synced=False)
    saved = _save(db, account, attachment, blobs=blobs)
    assert saved.changed and not saved.warning and not drive.files
    with blobs[0].open(saved.attachment.digest) as stream:
        assert stream.read() == ANNOTATED
