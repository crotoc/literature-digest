from domain.rooms import (
    KIND_CHAT,
    KIND_INTENT,
    UNAVAILABLE,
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


def test_same_owner_id_in_different_kinds_do_not_collide(db):
    set_room(db, 1, KIND_CHAT, 3, 9, 10)
    set_room(db, 1, KIND_INTENT, 3, 9, 20)
    assert get_room(db, 1, KIND_CHAT, 3, 9) == 10
    assert get_room(db, 1, KIND_INTENT, 3, 9) == 20
    assert [r.owner_kind for r in list_rooms(db, 1, owner_kind=KIND_INTENT)] == [KIND_INTENT]


def test_unavailable_marker_is_cached_but_not_listed_as_a_real_room(db):
    set_room(db, 1, KIND_INTENT, 3, 9, UNAVAILABLE)
    assert get_room(db, 1, KIND_INTENT, 3, 9) == UNAVAILABLE
    assert list_rooms(db, 1) == []
    assert len(list_rooms(db, 1, real_only=False)) == 1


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
