from domain.rooms import (
    KIND_CHAT,
    forget_destination,
    forget_room,
    get_room,
    list_rooms,
    set_room,
)


def test_set_then_get_and_overwrite(db):
    assert get_room(db, 1, KIND_CHAT, 7, 9) is None
    set_room(db, 1, KIND_CHAT, 7, 9, 85)
    assert get_room(db, 1, KIND_CHAT, 7, 9) == 85
    set_room(db, 1, KIND_CHAT, 7, 9, 86)
    assert get_room(db, 1, KIND_CHAT, 7, 9) == 86
    assert len(list_rooms(db, 1)) == 1


def test_rooms_are_private_to_the_account(db):
    set_room(db, 1, KIND_CHAT, 7, 9, 85)
    assert get_room(db, 2, KIND_CHAT, 7, 9) is None
    assert list_rooms(db, 2) == []


def test_forget_room_only_touches_own_account(db):
    row = set_room(db, 1, KIND_CHAT, 7, 9, 85)
    forget_room(db, row.id, account_id=2)
    assert get_room(db, 1, KIND_CHAT, 7, 9) == 85
    forget_room(db, row.id, account_id=1)
    assert get_room(db, 1, KIND_CHAT, 7, 9) is None


def test_forget_destination_clears_its_rooms_only(db):
    set_room(db, 1, KIND_CHAT, 7, 9, 85)
    set_room(db, 1, KIND_CHAT, 8, 10, 86)
    forget_destination(db, 1, 9)
    assert get_room(db, 1, KIND_CHAT, 7, 9) is None
    assert get_room(db, 1, KIND_CHAT, 8, 10) == 86
