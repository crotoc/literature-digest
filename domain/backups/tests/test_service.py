from datetime import timedelta

import pytest

from caps.secrets import derive_key, encrypt
from domain.backups import (
    MAX_REVEAL_FAILURES,
    BackupNotFound,
    RevealLocked,
    check_reveal_allowed,
    create_record,
    delete_record,
    get_record,
    list_records,
    note_download,
    note_reveal_failure,
    reveal_passphrase,
)
from domain.backups.service import _now

KEY = derive_key("a-long-enough-instance-passphrase", salt="salt-1234", purpose="backup-passphrases")
A, B = 1, 2


def _make(db, account=A, passphrase="P-ASS-PHRA-SE", **kwargs):
    return create_record(
        db, account_id=account, filename="b.smb", size_bytes=10, location="1/b.smb", tiers=["settings", "library"],
        include_secrets=True, summary={"works": 2},
        passphrase_ciphertext=encrypt(passphrase, key=KEY) if passphrase else None, **kwargs)


def test_records_are_listed_newest_first_and_private_to_the_account(db):
    first, second = _make(db), _make(db)
    _make(db, account=B)
    assert [r.id for r in list_records(db, account_id=A)] == [second.id, first.id]
    assert first.tiers == ["settings", "library"] and first.has_stored_passphrase
    with pytest.raises(BackupNotFound):
        get_record(db, account_id=B, record_id=first.id)
    with pytest.raises(BackupNotFound):
        delete_record(db, account_id=B, record_id=first.id)
    delete_record(db, account_id=A, record_id=first.id)
    assert [r.id for r in list_records(db, account_id=A)] == [second.id]


def test_reveal_returns_the_plaintext_and_stamps_the_view(db):
    record = _make(db)
    assert get_record(db, account_id=A, record_id=record.id).passphrase_viewed_at is None
    assert reveal_passphrase(db, account_id=A, record_id=record.id, key=KEY) == "P-ASS-PHRA-SE"
    assert get_record(db, account_id=A, record_id=record.id).passphrase_viewed_at is not None


def test_user_managed_passphrase_has_nothing_to_reveal(db):
    record = _make(db, passphrase=None)
    assert not record.has_stored_passphrase
    assert reveal_passphrase(db, account_id=A, record_id=record.id, key=KEY) is None


def test_too_many_wrong_attempts_lock_then_unlock_after_the_window(db):
    record = _make(db)
    left = None
    for _ in range(MAX_REVEAL_FAILURES):
        check_reveal_allowed(db, account_id=A, record_id=record.id)
        left = note_reveal_failure(db, account_id=A, record_id=record.id)
    assert left == 0
    with pytest.raises(RevealLocked) as locked:
        check_reveal_allowed(db, account_id=A, record_id=record.id)
    later = locked.value.until + timedelta(seconds=1)
    check_reveal_allowed(db, account_id=A, record_id=record.id, now=later)          # 过了锁定时间自动解开
    assert note_reveal_failure(db, account_id=A, record_id=record.id, now=later) == MAX_REVEAL_FAILURES - 1
    assert _now() is not None


def test_download_is_counted(db):
    record = _make(db)
    note_download(db, account_id=A, record_id=record.id)
    got = get_record(db, account_id=A, record_id=record.id)
    assert got.download_count == 1 and got.last_downloaded_at is not None
