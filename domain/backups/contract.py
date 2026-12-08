"""domain/backups 的对外表面。外部只许 import 这里的东西，不碰 models.py。"""

from domain.backups.service import (
    MAX_REVEAL_FAILURES,
    REVEAL_LOCK,
    BackupDTO,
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
    stored_passphrase,
    update_summary,
)

__all__ = [
    "MAX_REVEAL_FAILURES",
    "REVEAL_LOCK",
    "BackupDTO",
    "BackupNotFound",
    "RevealLocked",
    "check_reveal_allowed",
    "create_record",
    "delete_record",
    "get_record",
    "list_records",
    "note_download",
    "note_reveal_failure",
    "reveal_passphrase",
    "stored_passphrase", "update_summary",
]
