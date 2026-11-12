import pytest

from domain.folders.service import (
    AmbiguousFolderPath,
    FolderCycle,
    FolderNotFound,
    InvalidFolderPath,
    WorkFolderNotFound,
    add_work_to_folder,
    create_folder,
    delete_folder,
    ensure_folder_path,
    folder_path_of,
    get_folder,
    list_folder_paths,
    list_folders,
    list_folders_for_work,
    list_work_ids_in_folder,
    move_folder,
    remove_work_from_folder,
    rename_folder,
    resolve_folder_path,
)

LIBRARY = 1
OTHER_LIBRARY = 2
WORK_A = 101
WORK_B = 102


# ── create_folder / get_folder ───────────────────────────────────────────


def test_create_folder_strips_name(db):
    folder = create_folder(db, library_id=LIBRARY, name="  Papers  ")
    assert folder.name == "Papers"


def test_create_folder_rejects_empty_name(db):
    with pytest.raises(ValueError):
        create_folder(db, library_id=LIBRARY, name="   ")


def test_create_folder_defaults_to_root(db):
    folder = create_folder(db, library_id=LIBRARY, name="Root Folder")
    assert folder.parent_folder_id is None


def test_create_nested_folder(db):
    parent = create_folder(db, library_id=LIBRARY, name="Parent")
    child = create_folder(db, library_id=LIBRARY, name="Child", parent_folder_id=parent.id)
    assert child.parent_folder_id == parent.id


def test_create_folder_missing_parent_raises(db):
    with pytest.raises(FolderNotFound):
        create_folder(db, library_id=LIBRARY, name="Orphan", parent_folder_id=999)


def test_create_folder_parent_in_other_library_raises(db):
    parent = create_folder(db, library_id=OTHER_LIBRARY, name="Parent")
    with pytest.raises(ValueError):
        create_folder(db, library_id=LIBRARY, name="Child", parent_folder_id=parent.id)


def test_get_folder_missing_raises(db):
    with pytest.raises(FolderNotFound):
        get_folder(db, 999)


# ── rename_folder ─────────────────────────────────────────────────────────


def test_rename_folder_ok(db):
    folder = create_folder(db, library_id=LIBRARY, name="Old Name")
    renamed = rename_folder(db, folder.id, "New Name")
    assert renamed.name == "New Name"


def test_rename_folder_rejects_empty_name(db):
    folder = create_folder(db, library_id=LIBRARY, name="X")
    with pytest.raises(ValueError):
        rename_folder(db, folder.id, "   ")


def test_rename_folder_missing_raises(db):
    with pytest.raises(FolderNotFound):
        rename_folder(db, 999, "New Name")


# ── move_folder ───────────────────────────────────────────────────────────


def test_move_folder_to_root(db):
    parent = create_folder(db, library_id=LIBRARY, name="Parent")
    child = create_folder(db, library_id=LIBRARY, name="Child", parent_folder_id=parent.id)
    moved = move_folder(db, child.id, None)
    assert moved.parent_folder_id is None


def test_move_folder_to_another_parent(db):
    a = create_folder(db, library_id=LIBRARY, name="A")
    b = create_folder(db, library_id=LIBRARY, name="B")
    moved = move_folder(db, a.id, b.id)
    assert moved.parent_folder_id == b.id


def test_move_folder_rejects_self_as_parent(db):
    folder = create_folder(db, library_id=LIBRARY, name="X")
    with pytest.raises(FolderCycle):
        move_folder(db, folder.id, folder.id)


def test_move_folder_rejects_moving_into_own_descendant(db):
    grandparent = create_folder(db, library_id=LIBRARY, name="Grandparent")
    parent = create_folder(db, library_id=LIBRARY, name="Parent", parent_folder_id=grandparent.id)
    child = create_folder(db, library_id=LIBRARY, name="Child", parent_folder_id=parent.id)

    with pytest.raises(FolderCycle):
        move_folder(db, grandparent.id, child.id)


def test_move_folder_missing_raises(db):
    with pytest.raises(FolderNotFound):
        move_folder(db, 999, None)


def test_move_folder_into_missing_parent_raises(db):
    folder = create_folder(db, library_id=LIBRARY, name="X")
    with pytest.raises(FolderNotFound):
        move_folder(db, folder.id, 999)


def test_move_folder_across_library_raises(db):
    folder = create_folder(db, library_id=LIBRARY, name="X")
    other = create_folder(db, library_id=OTHER_LIBRARY, name="Y")
    with pytest.raises(ValueError):
        move_folder(db, folder.id, other.id)


# ── delete_folder ───────────────────────────────────────────────────────────


def test_delete_leaf_folder(db):
    folder = create_folder(db, library_id=LIBRARY, name="X")
    delete_folder(db, folder.id)
    with pytest.raises(FolderNotFound):
        get_folder(db, folder.id)


def test_delete_folder_cascades_to_children(db):
    parent = create_folder(db, library_id=LIBRARY, name="Parent")
    child = create_folder(db, library_id=LIBRARY, name="Child", parent_folder_id=parent.id)
    grandchild = create_folder(db, library_id=LIBRARY, name="Grandchild", parent_folder_id=child.id)

    delete_folder(db, parent.id)

    with pytest.raises(FolderNotFound):
        get_folder(db, child.id)
    with pytest.raises(FolderNotFound):
        get_folder(db, grandchild.id)


def test_delete_folder_removes_work_associations_but_not_the_idea_of_the_work(db):
    folder = create_folder(db, library_id=LIBRARY, name="X")
    add_work_to_folder(db, library_id=LIBRARY, work_id=WORK_A, folder_id=folder.id)

    delete_folder(db, folder.id)

    # 关联没了，但这只是本模块自己的表——works 本身是不是还活着不归这里管
    assert list_folders_for_work(db, WORK_A) == []


def test_delete_folder_missing_raises(db):
    with pytest.raises(FolderNotFound):
        delete_folder(db, 999)


def test_delete_folder_does_not_affect_siblings(db):
    kept = create_folder(db, library_id=LIBRARY, name="Kept")
    gone = create_folder(db, library_id=LIBRARY, name="Gone")
    delete_folder(db, gone.id)
    assert get_folder(db, kept.id).id == kept.id


# ── list_folders ───────────────────────────────────────────────────────────


def test_list_folders_without_parent_filter_returns_all_flat(db):
    a = create_folder(db, library_id=LIBRARY, name="A")
    b = create_folder(db, library_id=LIBRARY, name="B", parent_folder_id=a.id)

    folders = list_folders(db, library_id=LIBRARY)
    assert {f.id for f in folders} == {a.id, b.id}


def test_list_folders_filtered_by_root_parent(db):
    root = create_folder(db, library_id=LIBRARY, name="Root")
    create_folder(db, library_id=LIBRARY, name="Child", parent_folder_id=root.id)

    roots = list_folders(db, library_id=LIBRARY, parent_folder_id=None)
    assert [f.id for f in roots] == [root.id]


def test_list_folders_filtered_by_specific_parent(db):
    root = create_folder(db, library_id=LIBRARY, name="Root")
    child = create_folder(db, library_id=LIBRARY, name="Child", parent_folder_id=root.id)
    create_folder(db, library_id=LIBRARY, name="Grandchild", parent_folder_id=child.id)

    children = list_folders(db, library_id=LIBRARY, parent_folder_id=root.id)
    assert [f.id for f in children] == [child.id]


def test_list_folders_scoped_to_library(db):
    create_folder(db, library_id=LIBRARY, name="Mine")
    create_folder(db, library_id=OTHER_LIBRARY, name="Not mine")

    folders = list_folders(db, library_id=LIBRARY)
    assert len(folders) == 1
    assert folders[0].name == "Mine"


# ── work ↔ folder 关联 ───────────────────────────────────────────────────


def test_add_work_to_folder_then_list_both_directions(db):
    folder = create_folder(db, library_id=LIBRARY, name="X")
    add_work_to_folder(db, library_id=LIBRARY, work_id=WORK_A, folder_id=folder.id)

    assert [f.id for f in list_folders_for_work(db, WORK_A)] == [folder.id]
    assert list_work_ids_in_folder(db, folder.id) == [WORK_A]


def test_add_work_to_folder_is_idempotent(db):
    folder = create_folder(db, library_id=LIBRARY, name="X")
    first = add_work_to_folder(db, library_id=LIBRARY, work_id=WORK_A, folder_id=folder.id)
    second = add_work_to_folder(db, library_id=LIBRARY, work_id=WORK_A, folder_id=folder.id)
    assert first.id == second.id
    assert list_work_ids_in_folder(db, folder.id) == [WORK_A]


def test_add_work_to_folder_missing_folder_raises(db):
    with pytest.raises(FolderNotFound):
        add_work_to_folder(db, library_id=LIBRARY, work_id=WORK_A, folder_id=999)


def test_add_work_to_folder_wrong_library_raises(db):
    folder = create_folder(db, library_id=OTHER_LIBRARY, name="X")
    with pytest.raises(ValueError):
        add_work_to_folder(db, library_id=LIBRARY, work_id=WORK_A, folder_id=folder.id)


def test_work_can_be_in_multiple_folders(db):
    folder_a = create_folder(db, library_id=LIBRARY, name="A")
    folder_b = create_folder(db, library_id=LIBRARY, name="B")
    add_work_to_folder(db, library_id=LIBRARY, work_id=WORK_A, folder_id=folder_a.id)
    add_work_to_folder(db, library_id=LIBRARY, work_id=WORK_A, folder_id=folder_b.id)

    assert {f.id for f in list_folders_for_work(db, WORK_A)} == {folder_a.id, folder_b.id}


def test_folder_can_contain_multiple_works(db):
    folder = create_folder(db, library_id=LIBRARY, name="X")
    add_work_to_folder(db, library_id=LIBRARY, work_id=WORK_A, folder_id=folder.id)
    add_work_to_folder(db, library_id=LIBRARY, work_id=WORK_B, folder_id=folder.id)

    assert set(list_work_ids_in_folder(db, folder.id)) == {WORK_A, WORK_B}


def test_remove_work_from_folder_ok(db):
    folder = create_folder(db, library_id=LIBRARY, name="X")
    add_work_to_folder(db, library_id=LIBRARY, work_id=WORK_A, folder_id=folder.id)
    remove_work_from_folder(db, work_id=WORK_A, folder_id=folder.id)
    assert list_work_ids_in_folder(db, folder.id) == []


def test_remove_work_from_folder_missing_raises(db):
    folder = create_folder(db, library_id=LIBRARY, name="X")
    with pytest.raises(WorkFolderNotFound):
        remove_work_from_folder(db, work_id=WORK_A, folder_id=folder.id)


def test_list_folders_for_work_empty_when_none(db):
    assert list_folders_for_work(db, WORK_A) == []


def test_list_work_ids_in_folder_empty_when_none(db):
    folder = create_folder(db, library_id=LIBRARY, name="X")
    assert list_work_ids_in_folder(db, folder.id) == []


# ── resolve_folder_path / folder_path_of ─────────────────────────────────


def test_resolve_folder_path_walks_down_from_the_root(db):
    f2 = create_folder(db, library_id=LIBRARY, name="f2")
    f1 = create_folder(db, library_id=LIBRARY, name="f1", parent_folder_id=f2.id)

    assert resolve_folder_path(db, library_id=LIBRARY, path="f2/f1").id == f1.id


def test_a_nested_folder_does_not_answer_to_its_bare_name(db):
    """★ 用户 2026-10-28 定的规矩：路径是从根开始的完整路径。服务器上是
    `f2/f1` 时传 `f1` **算不匹配**——"树里哪儿有个叫 f1 的"可以有多个答案，
    而调用方要的是一个确定的文件夹。

    这条断言承重：去掉逐级下行、改成"在整库里按名字找"，它会红。
    """
    f2 = create_folder(db, library_id=LIBRARY, name="f2")
    create_folder(db, library_id=LIBRARY, name="f1", parent_folder_id=f2.id)

    with pytest.raises(FolderNotFound):
        resolve_folder_path(db, library_id=LIBRARY, path="f1")


def test_resolve_folder_path_says_which_level_failed_and_what_is_there(db):
    """只说"没找到"的话，用户不知道自己错在第几段。"""
    f2 = create_folder(db, library_id=LIBRARY, name="f2")
    create_folder(db, library_id=LIBRARY, name="kept", parent_folder_id=f2.id)

    with pytest.raises(FolderNotFound) as excinfo:
        resolve_folder_path(db, library_id=LIBRARY, path="f2/typo")
    message = str(excinfo.value)
    assert "f2" in message and "typo" in message
    assert "kept" in message, "报错要说出那一级实际有哪些"


def test_resolve_folder_path_refuses_to_pick_between_two_same_named_siblings(db):
    """`folders` 表上没有唯一约束，同名兄弟是真能存在的状态。此时挑一个
    意味着一批文献进了另一个文件夹，而请求成功返回——所以报错。"""
    a = create_folder(db, library_id=LIBRARY, name="dup")
    b = create_folder(db, library_id=LIBRARY, name="dup")
    assert a.id != b.id

    with pytest.raises(AmbiguousFolderPath) as excinfo:
        resolve_folder_path(db, library_id=LIBRARY, path="dup")
    assert str(a.id) in str(excinfo.value), "报错要带上候选的 id，用户才能改用 folder_id"


def test_resolve_folder_path_stays_inside_its_library(db):
    create_folder(db, library_id=OTHER_LIBRARY, name="elsewhere")

    with pytest.raises(FolderNotFound):
        resolve_folder_path(db, library_id=LIBRARY, path="elsewhere")


def test_resolve_folder_path_rejects_an_empty_segment(db):
    """★ 「路径写坏了」和「找不到」必须是两个异常：断言里那条
    `not isinstance(..., FolderNotFound)` 是承力的——两者合成一个类型的话，
    调用方（API 层）就只能回同一个状态码，而 404「找不到」会把人打发去翻
    文件夹列表，病根却在那个字符串上。"""
    create_folder(db, library_id=LIBRARY, name="f2")

    for bad in ("", "/", "f2/", "/f2", "f2//f1", " ", "f2/ /f1"):
        with pytest.raises(InvalidFolderPath) as caught:
            resolve_folder_path(db, library_id=LIBRARY, path=bad)
        assert not isinstance(caught.value, FolderNotFound), bad


def test_resolve_folder_path_ignores_padding_around_the_separators(db):
    """分隔符两边的空格不算名字的一部分——路径常常是从列表里拷出来的，
    `"f2 / f1"` 和 `"f2/f1"` 指的是同一个文件夹。
    （和上一条是同一个 `.strip()` 的两半：这边容，那边把只有空白的一段算空段。）"""
    f2 = create_folder(db, library_id=LIBRARY, name="f2")
    f1 = create_folder(db, library_id=LIBRARY, name="f1", parent_folder_id=f2.id)

    assert resolve_folder_path(db, library_id=LIBRARY, path=" f2 / f1 ").id == f1.id


def test_folder_path_of_is_the_inverse(db):
    top = create_folder(db, library_id=LIBRARY, name="top")
    mid = create_folder(db, library_id=LIBRARY, name="mid", parent_folder_id=top.id)
    leaf = create_folder(db, library_id=LIBRARY, name="leaf", parent_folder_id=mid.id)

    assert folder_path_of(db, leaf.id) == "top/mid/leaf"
    assert resolve_folder_path(db, library_id=LIBRARY, path="top/mid/leaf").id == leaf.id


def test_list_folder_paths_gives_each_folder_its_full_path(db):
    """`folder` 收完整路径，那调用方得有办法知道有哪些路径可填——否则"用路径
    不用 id"只是把一个猜不出来的数字换成一个猜不出来的字符串。"""
    top = create_folder(db, library_id=LIBRARY, name="top")
    mid = create_folder(db, library_id=LIBRARY, name="mid", parent_folder_id=top.id)
    create_folder(db, library_id=LIBRARY, name="leaf", parent_folder_id=mid.id)
    create_folder(db, library_id=OTHER_LIBRARY, name="elsewhere")

    paths = [path for _folder, path in list_folder_paths(db, library_id=LIBRARY)]
    assert paths == ["top", "top/mid", "top/mid/leaf"]
    assert all(resolve_folder_path(db, library_id=LIBRARY, path=p).name for p in paths), \
        "列出来的每条路径都必须能原样解析回去"


# ── ensure_folder_path ───────────────────────────────────────────────────


def test_ensure_folder_path_creates_the_missing_levels(db):
    create_folder(db, library_id=LIBRARY, name="top")

    folder, created = ensure_folder_path(db, library_id=LIBRARY, path="top/mid/leaf")
    assert created is True
    assert folder_path_of(db, folder.id) == "top/mid/leaf"
    assert [p for _f, p in list_folder_paths(db, library_id=LIBRARY)] == [
        "top", "top/mid", "top/mid/leaf"
    ]


def test_ensure_folder_path_is_idempotent_and_says_it_created_nothing(db):
    """★ `created` 承重：路径打错一个字母时这个函数会**悄悄建一个新文件夹**，
    而"找到了"和"刚建的"在返回值里长得一模一样。调用方必须能分辨，否则几百篇
    文献进了一个叫 `brwon` 的新文件夹而请求"成功"。
    """
    first, created_first = ensure_folder_path(db, library_id=LIBRARY, path="a/b")
    assert created_first is True

    again, created_again = ensure_folder_path(db, library_id=LIBRARY, path="a/b")
    assert again.id == first.id
    assert created_again is False, "第二次什么都没建，必须说实话"


def test_ensure_folder_path_still_refuses_an_ambiguous_level(db):
    """同名兄弟那一档**仍然报错，不新建**——指不到唯一一个的时候，新建第三个
    只会让它更糟。"""
    create_folder(db, library_id=LIBRARY, name="dup")
    create_folder(db, library_id=LIBRARY, name="dup")

    with pytest.raises(AmbiguousFolderPath):
        ensure_folder_path(db, library_id=LIBRARY, path="dup/child")


def test_ensure_folder_path_rejects_an_empty_segment(db):
    """写坏的路径里没有一个"该建成什么样"的答案，所以这一档不新建——断言
    连「一个文件夹都没多出来」一起钉，不然"报错了"和"报错之前先建了半截"
    分不出来。"""
    for bad in ("", "/", "a//b", "a/", " ", "a/ /b"):
        with pytest.raises(InvalidFolderPath) as caught:
            ensure_folder_path(db, library_id=LIBRARY, path=bad)
        assert not isinstance(caught.value, FolderNotFound), bad
    assert list_folders(db, library_id=LIBRARY, parent_folder_id=None) == []


def test_ensure_folder_path_stays_in_its_own_library(db):
    ensure_folder_path(db, library_id=LIBRARY, path="shared-name")
    assert [p for _f, p in list_folder_paths(db, library_id=OTHER_LIBRARY)] == []

    folder, created = ensure_folder_path(db, library_id=OTHER_LIBRARY, path="shared-name")
    assert created is True, "另一个库里同名的那个要单独建，不能复用"
    assert get_folder(db, folder.id).library_id == OTHER_LIBRARY
