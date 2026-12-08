import pytest

from domain.libraries.service import (
    DuplicateMembership,
    LastOwnerRequired,
    LibraryNotFound,
    NotLibraryOwner,
    add_member,
    create_library,
    default_library_for_account,
    list_libraries_for_account,
    list_members,
    remove_member,
    rename_library,
    resolve_scope,
    update_member_role,
)

OWNER = 1
OTHER = 2
STRANGER = 3


def _make_library(db, *, owner_account_id=OWNER, name="Alice's library"):
    return create_library(db, owner_account_id=owner_account_id, name=name)


# ── create_library / get_library ──────────────────────────────────────────


def test_create_library_makes_owner_member(db):
    library = _make_library(db)
    membership = resolve_scope(db, account_id=OWNER, library_id=library.id)
    assert membership.role == "owner"


# ── rename_library ─────────────────────────────────────────────────────────


def test_rename_library_by_non_member_raises(db):
    library = _make_library(db)
    with pytest.raises(LibraryNotFound):
        rename_library(db, library_id=library.id, name="Hijacked", acting_account_id=STRANGER)


# ── list_libraries_for_account ─────────────────────────────────────────────


def test_list_libraries_for_account_only_shows_member_libraries(db):
    mine = _make_library(db, owner_account_id=OWNER, name="mine")
    _make_library(db, owner_account_id=OTHER, name="not mine")

    libraries = list_libraries_for_account(db, OWNER)
    assert [library.id for library in libraries] == [mine.id]


# ── resolve_scope ────────────────────────────────────────────────────────


def test_resolve_scope_non_member_raises_same_error_as_missing_library(db):
    """库存在但不是成员，和库根本不存在，必须报同一个异常类型——
    不然等于向非成员泄露"这个 id 是真的"。"""
    library = _make_library(db)
    with pytest.raises(LibraryNotFound):
        resolve_scope(db, account_id=STRANGER, library_id=library.id)


# ── list_members ───────────────────────────────────────────────────────────


def test_list_members_requires_membership(db):
    library = _make_library(db)
    with pytest.raises(LibraryNotFound):
        list_members(db, library_id=library.id, acting_account_id=STRANGER)


# ── add_member ───────────────────────────────────────────────────────────


def test_add_member_by_non_owner_raises(db):
    library = _make_library(db)
    add_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER, role="member")
    with pytest.raises(NotLibraryOwner):
        add_member(db, library_id=library.id, account_id=STRANGER, acting_account_id=OTHER)


def test_add_member_duplicate_raises(db):
    library = _make_library(db)
    with pytest.raises(DuplicateMembership):
        add_member(db, library_id=library.id, account_id=OWNER, acting_account_id=OWNER)


# ── remove_member ──────────────────────────────────────────────────────────


def test_remove_member_by_owner_ok(db):
    library = _make_library(db)
    add_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER)
    remove_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER)
    with pytest.raises(LibraryNotFound):
        resolve_scope(db, account_id=OTHER, library_id=library.id)


def test_remove_member_last_owner_raises(db):
    library = _make_library(db)
    with pytest.raises(LastOwnerRequired):
        remove_member(db, library_id=library.id, account_id=OWNER, acting_account_id=OWNER)


def test_remove_member_by_non_owner_raises(db):
    library = _make_library(db)
    add_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER, role="member")
    with pytest.raises(NotLibraryOwner):
        remove_member(db, library_id=library.id, account_id=OWNER, acting_account_id=OTHER)


# ── update_member_role ─────────────────────────────────────────────────────


def test_update_member_role_demote_last_owner_raises(db):
    library = _make_library(db)
    with pytest.raises(LastOwnerRequired):
        update_member_role(
            db, library_id=library.id, account_id=OWNER, new_role="member", acting_account_id=OWNER
        )


def test_update_member_role_by_non_owner_raises(db):
    library = _make_library(db)
    add_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER, role="member")
    with pytest.raises(NotLibraryOwner):
        update_member_role(
            db, library_id=library.id, account_id=OWNER, new_role="member", acting_account_id=OTHER
        )


# ── list_libraries_for_account(role=...)（2026-10-27）────────────────────
#
# 「这件事该作用在哪些库上」和「我能看到哪些库」是两个问题。按模板重整附件
# 名字只该作用在**我自己的**库上（用户：别人分享的库是别人的）。


def test_listing_by_owner_role_leaves_out_libraries_shared_with_me(db):
    mine = create_library(db, owner_account_id=OWNER, name="我的库")
    theirs = create_library(db, owner_account_id=OTHER, name="别人的库")
    add_member(db, library_id=theirs.id, account_id=OWNER,
               role="member", acting_account_id=OTHER)

    all_visible = list_libraries_for_account(db, OWNER)
    owned = list_libraries_for_account(db, OWNER, role="owner")

    assert {lib.id for lib in all_visible} == {mine.id, theirs.id}
    assert [lib.id for lib in owned] == [mine.id]


# ── default_library_for_account ──────────────────────────────────────────


def test_the_default_library_is_the_first_one_the_list_returns(db):
    """★ 「默认库是哪个」只有一个住处。这条断言钉的是**和 `list_` 一致**，
    不是某个具体的排序取值——`/library` 页面和 `app/api/v1` 都靠它，两边算出
    不同的库会让用户在网页上看 A 库、脚本往 B 库里灌，而两边都"成功"。

    必须建两个库才测得出来：只有一个库时任何排序都给同一个答案（§63.3：
    断言里两个值在正确实现下本来就相等，这条断言不验证任何东西）。
    """
    first = _make_library(db, name="Zed library")
    second = _make_library(db, name="Alpha library")

    listed = list_libraries_for_account(db, OWNER)
    assert len(listed) == 2, listed
    assert default_library_for_account(db, OWNER).id == listed[0].id
    assert {row.id for row in listed} == {first.id, second.id}
