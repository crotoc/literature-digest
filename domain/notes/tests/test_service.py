from domain.notes.service import get_note, list_notes_for_works, set_note

LIBRARY = 1
WORK_A = 101
WORK_B = 102
WORK_C = 103


def test_set_note_overwrites_existing_content(db):
    set_note(db, library_id=LIBRARY, work_id=WORK_A, content="first draft")
    updated = set_note(db, library_id=LIBRARY, work_id=WORK_A, content="revised draft")
    assert updated.content == "revised draft"
    # 同一个 work 永远只有一条笔记行，不是追加历史
    assert get_note(db, WORK_A).id == updated.id


def test_set_note_with_empty_string_clears_it(db):
    set_note(db, library_id=LIBRARY, work_id=WORK_A, content="something")
    cleared = set_note(db, library_id=LIBRARY, work_id=WORK_A, content="")
    assert cleared is None
    assert get_note(db, WORK_A) is None


def test_list_notes_for_works_returns_only_existing(db):
    set_note(db, library_id=LIBRARY, work_id=WORK_A, content="note A")
    set_note(db, library_id=LIBRARY, work_id=WORK_B, content="note B")
    # WORK_C 没有笔记

    notes = list_notes_for_works(db, [WORK_A, WORK_B, WORK_C])
    assert set(notes.keys()) == {WORK_A, WORK_B}
    assert notes[WORK_A].content == "note A"
    assert notes[WORK_B].content == "note B"
