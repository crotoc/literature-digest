"""domain/notes。详见 contract.py。"""

from domain.notes.contract import (
    WorkNoteDTO,
    get_note,
    list_notes_for_works,
    list_work_ids_with_notes,
    set_note,
)

__all__ = [
    "WorkNoteDTO",
    "get_note",
    "list_notes_for_works",
    "list_work_ids_with_notes",
    "set_note",
]
