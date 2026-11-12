import pytest

from domain.libraries.service import (
    DuplicateMembership,
    LastOwnerRequired,
    LibraryNotFound,
    MembershipNotFound,
    NotLibraryOwner,
    add_member,
    create_library,
    default_library_for_account,
    get_library,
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


def test_create_library_strips_name(db):
    library = create_library(db, owner_account_id=OWNER, name="  Padded  ")
    assert library.name == "Padded"


def test_create_library_rejects_empty_name(db):
    with pytest.raises(ValueError):
        create_library(db, owner_account_id=OWNER, name="   ")


def test_get_library_returns_dto(db):
    created = _make_library(db)
    fetched = get_library(db, created.id)
    assert fetched == created


def test_get_library_missing_raises(db):
    with pytest.raises(LibraryNotFound):
        get_library(db, 999)


# ── rename_library ─────────────────────────────────────────────────────────


def test_rename_library_by_member_ok(db):
    library = _make_library(db)
    add_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER, role="member")
    renamed = rename_library(db, library_id=library.id, name="New Name", acting_account_id=OTHER)
    assert renamed.name == "New Name"


def test_rename_library_by_non_member_raises(db):
    library = _make_library(db)
    with pytest.raises(LibraryNotFound):
        rename_library(db, library_id=library.id, name="Hijacked", acting_account_id=STRANGER)


def test_rename_library_rejects_empty_name(db):
    library = _make_library(db)
    with pytest.raises(ValueError):
        rename_library(db, library_id=library.id, name="  ", acting_account_id=OWNER)


# ── list_libraries_for_account ─────────────────────────────────────────────


def test_list_libraries_for_account_only_shows_member_libraries(db):
    mine = _make_library(db, owner_account_id=OWNER, name="mine")
    _make_library(db, owner_account_id=OTHER, name="not mine")

    libraries = list_libraries_for_account(db, OWNER)
    assert [library.id for library in libraries] == [mine.id]


# ── resolve_scope ────────────────────────────────────────────────────────


def test_resolve_scope_returns_membership(db):
    library = _make_library(db)
    membership = resolve_scope(db, account_id=OWNER, library_id=library.id)
    assert membership.library_id == library.id
    assert membership.account_id == OWNER
    assert membership.role == "owner"


def test_resolve_scope_missing_library_raises(db):
    with pytest.raises(LibraryNotFound):
        resolve_scope(db, account_id=OWNER, library_id=999)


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


def test_list_members_returns_all_including_non_owner(db):
    library = _make_library(db)
    add_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER, role="member")

    members = list_members(db, library_id=library.id, acting_account_id=OTHER)
    assert {m.account_id for m in members} == {OWNER, OTHER}


# ── add_member ───────────────────────────────────────────────────────────


def test_add_member_by_owner_ok(db):
    library = _make_library(db)
    membership = add_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER)
    assert membership.role == "member"


def test_add_member_by_non_owner_raises(db):
    library = _make_library(db)
    add_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER, role="member")
    with pytest.raises(NotLibraryOwner):
        add_member(db, library_id=library.id, account_id=STRANGER, acting_account_id=OTHER)


def test_add_member_duplicate_raises(db):
    library = _make_library(db)
    with pytest.raises(DuplicateMembership):
        add_member(db, library_id=library.id, account_id=OWNER, acting_account_id=OWNER)


def test_add_member_invalid_role_raises(db):
    library = _make_library(db)
    with pytest.raises(ValueError):
        add_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER, role="admin")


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


def test_remove_member_missing_raises(db):
    library = _make_library(db)
    with pytest.raises(MembershipNotFound):
        remove_member(db, library_id=library.id, account_id=STRANGER, acting_account_id=OWNER)


# ── update_member_role ─────────────────────────────────────────────────────


def test_update_member_role_ok(db):
    library = _make_library(db)
    add_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER, role="member")
    updated = update_member_role(
        db, library_id=library.id, account_id=OTHER, new_role="owner", acting_account_id=OWNER
    )
    assert updated.role == "owner"


def test_update_member_role_demote_last_owner_raises(db):
    library = _make_library(db)
    with pytest.raises(LastOwnerRequired):
        update_member_role(
            db, library_id=library.id, account_id=OWNER, new_role="member", acting_account_id=OWNER
        )


def test_update_member_role_demote_one_of_two_owners_ok(db):
    library = _make_library(db)
    add_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER, role="owner")
    updated = update_member_role(
        db, library_id=library.id, account_id=OWNER, new_role="member", acting_account_id=OTHER
    )
    assert updated.role == "member"


def test_update_member_role_invalid_role_raises(db):
    library = _make_library(db)
    add_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER, role="member")
    with pytest.raises(ValueError):
        update_member_role(
            db, library_id=library.id, account_id=OTHER, new_role="admin", acting_account_id=OWNER
        )


def test_update_member_role_by_non_owner_raises(db):
    library = _make_library(db)
    add_member(db, library_id=library.id, account_id=OTHER, acting_account_id=OWNER, role="member")
    with pytest.raises(NotLibraryOwner):
        update_member_role(
            db, library_id=library.id, account_id=OWNER, new_role="member", acting_account_id=OTHER
        )


def test_update_member_role_missing_member_raises(db):
    library = _make_library(db)
    with pytest.raises(MembershipNotFound):
        update_member_role(
            db, library_id=library.id, account_id=STRANGER, new_role="owner", acting_account_id=OWNER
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


def test_listing_by_member_role_is_the_other_half(db):
    mine = create_library(db, owner_account_id=OWNER, name="我的库")
    theirs = create_library(db, owner_account_id=OTHER, name="别人的库")
    add_member(db, library_id=theirs.id, account_id=OWNER,
               role="member", acting_account_id=OTHER)

    assert [lib.id for lib in list_libraries_for_account(db, OWNER, role="member")] == [theirs.id]
    assert mine.id not in {lib.id for lib in list_libraries_for_account(db, OWNER, role="member")}


def test_listing_without_a_role_still_means_everything_i_can_see(db):
    """★ 默认值不许变：库切换器、去重页、发现那几处要的是"我能看到的全部"。"""
    mine = create_library(db, owner_account_id=OWNER, name="我的库")
    theirs = create_library(db, owner_account_id=OTHER, name="别人的库")
    add_member(db, library_id=theirs.id, account_id=OWNER,
               role="member", acting_account_id=OTHER)

    #: 断言的是**具体是哪两个**，不是"有两个"——后者在两个库都错了的时候
    #: 照样绿。
    assert {lib.id for lib in list_libraries_for_account(db, OWNER)} == {mine.id, theirs.id}


def test_an_unknown_role_is_refused_rather_than_silently_matching_nothing(db):
    """打错一个字返回空列表的话，"我一个库都没有"和"我把 role 拼错了"长得
    一模一样，而后者会让一次全账号重整静悄悄什么都不做。"""
    create_library(db, owner_account_id=OWNER, name="我的库")
    with pytest.raises(ValueError):
        list_libraries_for_account(db, OWNER, role="onwer")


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


def test_an_account_with_no_library_raises(db):
    """注册时必然自动建一个同名个人库，走到这里说明数据状态本身坏了——
    报错而不是返回 None，否则调用方会拿着 None 往下走。"""
    with pytest.raises(LibraryNotFound):
        default_library_for_account(db, STRANGER)
