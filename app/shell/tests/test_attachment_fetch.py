# ruff: noqa: F811, F401
"""服务器上没有附件字节时，按指针从网盘取回；取回的要和摘要对得上。"""

import pytest

from app.shell import attachment_fetch, attachment_sync, storage_targets
from app.shell.tests.test_attachment_sync import KEY, PDF, _paper, _setup, blobs, db, drive  # noqa: F401
from caps.remotestore import RemoteUnavailable
from domain.attachments import list_attachments_for_work
from infra.db import bind_library


def _synced(db, drive, blobs):
    account, _ = _setup(db)
    library, work = _paper(db, account, blobs)
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    bind_library(db, library)
    [attachment] = list_attachments_for_work(db, work.id)
    return account, attachment


def _evict(blobs, attachment):
    from caps.blobstore import key_for
    blobs[1].delete(key_for(attachment.digest))


def test_fetches_back_from_the_drive_when_the_server_copy_is_gone(db, drive, blobs):
    account, attachment = _synced(db, drive, blobs)
    _evict(blobs, attachment)
    assert not blobs[0].exists(attachment.digest)
    assert attachment_fetch.ensure_local(db, account.id, attachment, blob_store=blobs[0], secret_key=KEY) is True
    with blobs[0].open(attachment.digest) as stream:
        assert stream.read() == PDF


def test_does_nothing_when_the_server_copy_exists(db, drive, blobs):
    account, attachment = _synced(db, drive, blobs)
    drive.files.clear()                                   # 网盘不可用也不影响本地有的
    assert attachment_fetch.ensure_local(db, account.id, attachment, blob_store=blobs[0], secret_key=KEY) is False


def test_content_that_does_not_match_is_not_kept(db, drive, blobs):
    account, attachment = _synced(db, drive, blobs)
    _evict(blobs, attachment)
    path = f"scholarMind/files/{attachment.remote_path}"
    drive.files[path] = (b"tampered", drive.files[path][1])
    with pytest.raises(attachment_fetch.AttachmentUnavailable, match="对不上"):
        attachment_fetch.ensure_local(db, account.id, attachment, blob_store=blobs[0], secret_key=KEY)
    assert not blobs[0].exists(attachment.digest)


def test_missing_on_the_drive_gives_a_readable_reason(db, drive, blobs):
    account, attachment = _synced(db, drive, blobs)
    _evict(blobs, attachment)
    drive.files.clear()
    with pytest.raises(attachment_fetch.AttachmentUnavailable, match="找不到"):
        attachment_fetch.ensure_local(db, account.id, attachment, blob_store=blobs[0], secret_key=KEY)


def test_no_attachment_drive_configured(db, drive, blobs):
    account, attachment = _synced(db, drive, blobs)
    _evict(blobs, attachment)
    [target] = storage_targets.list_targets(db, account.id)
    storage_targets.set_attachments(db, account.id, target.id, False)
    with pytest.raises(attachment_fetch.AttachmentUnavailable, match="没有设置"):
        attachment_fetch.ensure_local(db, account.id, attachment, blob_store=blobs[0], secret_key=KEY)


def test_drive_outage_is_reported_not_raised_raw(db, drive, blobs, monkeypatch):
    account, attachment = _synced(db, drive, blobs)
    _evict(blobs, attachment)

    def boom(path):
        raise RemoteUnavailable("连不上")
    monkeypatch.setattr(drive, "get", boom)
    with pytest.raises(attachment_fetch.AttachmentUnavailable, match="取回失败"):
        attachment_fetch.ensure_local(db, account.id, attachment, blob_store=blobs[0], secret_key=KEY)
