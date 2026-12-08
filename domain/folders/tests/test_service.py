import pytest

from domain.folders.service import (
    AmbiguousFolderPath,
    FolderCycle,
    FolderNotFound,
    InvalidFolderPath,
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
    resolve_folder_path,
)

LIBRARY = 1
OTHER_LIBRARY = 2
WORK_A = 101


# ── create_folder / get_folder ───────────────────────────────────────────


def test_create_nested_folder(db):
    parent = create_folder(db, library_id=LIBRARY, name="Parent")
    child = create_folder(db, library_id=LIBRARY, name="Child", parent_folder_id=parent.id)
    assert child.parent_folder_id == parent.id


def test_create_folder_parent_in_other_library_raises(db):
    parent = create_folder(db, library_id=OTHER_LIBRARY, name="Parent")
    with pytest.raises(ValueError):
        create_folder(db, library_id=LIBRARY, name="Child", parent_folder_id=parent.id)


# ── move_folder ───────────────────────────────────────────────────────────


def test_move_folder_to_another_parent(db):
    a = create_folder(db, library_id=LIBRARY, name="A")
    b = create_folder(db, library_id=LIBRARY, name="B")
    moved = move_folder(db, a.id, b.id)
    assert moved.parent_folder_id == b.id


def test_move_folder_rejects_moving_into_own_descendant(db):
    grandparent = create_folder(db, library_id=LIBRARY, name="Grandparent")
    parent = create_folder(db, library_id=LIBRARY, name="Parent", parent_folder_id=grandparent.id)
    child = create_folder(db, library_id=LIBRARY, name="Child", parent_folder_id=parent.id)

    with pytest.raises(FolderCycle):
        move_folder(db, grandparent.id, child.id)


def test_move_folder_across_library_raises(db):
    folder = create_folder(db, library_id=LIBRARY, name="X")
    other = create_folder(db, library_id=OTHER_LIBRARY, name="Y")
    with pytest.raises(ValueError):
        move_folder(db, folder.id, other.id)


# ── delete_folder ───────────────────────────────────────────────────────────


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


# ── list_folders ───────────────────────────────────────────────────────────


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


def test_add_work_to_folder_wrong_library_raises(db):
    folder = create_folder(db, library_id=OTHER_LIBRARY, name="X")
    with pytest.raises(ValueError):
        add_work_to_folder(db, library_id=LIBRARY, work_id=WORK_A, folder_id=folder.id)


# ── resolve_folder_path / folder_path_of ─────────────────────────────────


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
