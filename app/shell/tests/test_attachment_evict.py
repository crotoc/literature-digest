# ruff: noqa: F811, F401
"""释放服务器副本：只有所有引用它的附件都已安全上网盘（且账号开着开关）才删。"""

from app.shell import attachment_evict, attachment_fetch, attachment_sync, storage_targets
from app.shell.tests.test_attachment_sync import KEY, PDF, _paper, _setup, blobs, db, drive
from caps.blobstore import key_for
from domain.accounts import create_account
from infra.db import bind_account, bind_library


def _on(db, account, cache_mb=0):
    [target] = storage_targets.list_targets(db, account.id)
    storage_targets.set_attachment_evict(db, account.id, target.id, True, cache_mb)
    db.commit()


def test_nothing_is_deleted_while_the_switch_is_off(db, drive, blobs):
    account, _ = _setup(db)
    library, work = _paper(db, account, blobs)
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    result = attachment_evict.evict(db, account.id, blob_store=blobs[0])
    assert result.freed == 0 and blobs[1].exists(key_for(next(iter(_digests(db, library)))))


def _digests(db, library):
    from domain.attachments import list_attachments_for_library
    bind_library(db, library)
    return {a.digest for a in list_attachments_for_library(db, library_id=library)}


def test_uploaded_files_are_freed_and_can_be_fetched_back(db, drive, blobs):
    account, _ = _setup(db)
    library, work = _paper(db, account, blobs)
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    _on(db, account)
    result = attachment_evict.evict(db, account.id, blob_store=blobs[0])
    assert (result.freed, result.kept) == (1, 0)
    [digest] = _digests(db, library)
    assert not blobs[0].exists(digest)
    from domain.attachments import list_attachments_for_library
    [attachment] = list_attachments_for_library(db, library_id=library)
    assert attachment_fetch.ensure_local(db, account.id, attachment, blob_store=blobs[0], secret_key=KEY)
    assert blobs[0].exists(digest)


def test_not_yet_uploaded_files_stay(db, drive, blobs):
    account, _ = _setup(db)
    library, work = _paper(db, account, blobs)          # 没 sync
    _on(db, account)
    assert attachment_evict.evict(db, account.id, blob_store=blobs[0]).freed == 0


def test_shared_content_stays_if_another_library_has_not_uploaded_it(db, drive, blobs):
    account, _ = _setup(db)
    first, _w = _paper(db, account, blobs, "甲")
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    second, _w2 = _paper(db, account, blobs, "乙")      # 同样内容的新库，还没传
    _on(db, account)
    result = attachment_evict.evict(db, account.id, blob_store=blobs[0])
    assert result.freed == 0 and result.kept == 1
    [digest] = _digests(db, first)
    assert blobs[0].exists(digest)


def test_another_account_without_the_switch_keeps_the_file(db, drive, blobs):
    account, _ = _setup(db)
    first, _w = _paper(db, account, blobs, "甲")
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    _on(db, account)
    other = create_account(db, username="bob", email="b@example.org", password="correct-horse-battery")
    bind_account(db, other.id)
    from domain.attachments import set_remote_location
    from domain.libraries import create_library
    from domain.works import create_work
    from features.uploading import upload_file
    lib = create_library(db, owner_account_id=other.id, name="B 的库").id
    bind_library(db, lib)
    work = create_work(db, library_id=lib, title="T", year=2026, authors=())
    upload_file(db, library_id=lib, work_id=work.id, filename="x.pdf", content=PDF, blob_store=blobs[0],
                naming_template=None)
    db.commit()
    result = attachment_evict.evict(db, account.id, blob_store=blobs[0])
    assert result.freed == 0


def test_cache_keeps_the_most_recently_used_within_the_limit(db, drive, blobs):
    import os
    account, _ = _setup(db)
    libs = []
    for i, name in enumerate(("甲", "乙", "丙")):
        libs.append(_paper(db, account, blobs, name, content=PDF + bytes([i]) * 600_000)[0])
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    digests = [next(iter(_digests(db, lib))) for lib in libs]
    for age, digest in enumerate(digests):                 # 甲最旧，丙最新
        path = blobs[1]._root / key_for(digest)
        os.utime(path, (1000 + age, 1000 + age))
    _on(db, account, cache_mb=0)
    [target] = storage_targets.list_targets(db, account.id)
    # 每个约 0.6 MB，上限 1 MB：只够留最近用过的那一个
    from domain.connections import get_connection, update_connection
    row = get_connection(db, target.id)
    update_connection(db, target.id, config={**row.config, "attachment_cache_mb": 1})
    db.commit()
    result = attachment_evict.evict(db, account.id, blob_store=blobs[0])
    assert result.freed == 2
    assert blobs[0].exists(digests[2]) and not blobs[0].exists(digests[0]) and not blobs[0].exists(digests[1])


def test_opening_a_cached_file_marks_it_recently_used(db, drive, blobs):
    import os
    account, _ = _setup(db)
    library, _w = _paper(db, account, blobs)
    attachment_sync.sync(db, account.id, secret_key=KEY, blob_store=blobs[0])
    [digest] = _digests(db, library)
    path = blobs[1]._root / key_for(digest)
    os.utime(path, (1000, 1000))
    from domain.attachments import list_attachments_for_library
    [attachment] = list_attachments_for_library(db, library_id=library)
    attachment_fetch.ensure_local(db, account.id, attachment, blob_store=blobs[0], secret_key=KEY)
    assert blobs[0].last_used(digest) > 1000
