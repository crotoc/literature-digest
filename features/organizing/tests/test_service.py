import pytest

from caps.bibformats import Person
from domain.attachments import create_attachment
from domain.folders import create_folder, list_folders_for_work
from domain.jobs import list_child_jobs
from domain.libraries import create_library
from domain.notes import get_note, set_note
from domain.tags import (
    add_tag_to_work,
    create_tag,
    get_tag,
    list_tags_for_work,
    list_work_tags,
    set_tag_enabled,
)
from domain.works import WorkNotFound, create_work, get_work
from features.organizing import (
    bulk_add_tag,
    bulk_add_to_folder,
    bulk_remove_ai_tags,
    bulk_remove_from_folder,
    bulk_restore,
    bulk_soft_delete,
    duplicate_one_work,
    purge_works,
)

ACCOUNT = 1


# ── 批量打标签 ───────────────────────────────────────────────────────────


def test_bulk_add_tag_isolates_cross_library_failure(db, library_id, work_id):
    other_library_id = create_library(db, owner_account_id=ACCOUNT, name="另一个库").id
    other_work_id = create_work(db, library_id=other_library_id, title="别的库里的文献").id
    tag = create_tag(db, library_id=library_id, name="重要")

    result = bulk_add_tag(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id, other_work_id], tag_id=tag.id
    )

    assert result.job.status == "failed"
    assert result.job.counts == {"total": 2, "done": 1, "failed": 1}
    statuses = {o.work_id: o.status for o in result.outcomes}
    assert statuses == {work_id: "done", other_work_id: "failed"}
    children = list_child_jobs(db, result.job.id)
    assert len(children) == 1
    assert "不属于这个库" in children[0].reason


def test_bulk_add_tag_rejects_tag_from_other_library_before_creating_job(db, library_id, work_id):
    other_library_id = create_library(db, owner_account_id=ACCOUNT, name="另一个库").id
    other_tag = create_tag(db, library_id=other_library_id, name="别的库的标签")

    with pytest.raises(ValueError):
        bulk_add_tag(db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id], tag_id=other_tag.id)


# ── 批量加移文件夹 ───────────────────────────────────────────────────────


def test_bulk_add_and_remove_folder(db, library_id):
    w1 = create_work(db, library_id=library_id, title="A").id
    w2 = create_work(db, library_id=library_id, title="B").id
    folder = create_folder(db, library_id=library_id, name="收藏夹")

    add_result = bulk_add_to_folder(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[w1, w2], folder_id=folder.id
    )
    assert add_result.job.status == "succeeded"
    assert {f.id for f in list_folders_for_work(db, w1)} == {folder.id}

    remove_result = bulk_remove_from_folder(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[w1], folder_id=folder.id
    )
    assert remove_result.job.status == "succeeded"
    assert list_folders_for_work(db, w1) == []


# ── 回收站：软删/恢复 ────────────────────────────────────────────────────


def test_bulk_soft_delete_and_restore_roundtrip(db, library_id, work_id):
    delete_result = bulk_soft_delete(db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id])
    assert delete_result.job.status == "succeeded"
    with pytest.raises(WorkNotFound):
        get_work(db, work_id)  # 默认视图看不到已删
    assert get_work(db, work_id, include_deleted=True).deleted_at is not None

    restore_result = bulk_restore(db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id])
    assert restore_result.job.status == "succeeded"
    assert get_work(db, work_id).deleted_at is None


# ── 彻底删除 ─────────────────────────────────────────────────────────────


def test_purge_rejects_work_not_in_trash(db, library_id, work_id):
    result = purge_works(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id], blob_store=None
    )
    assert result.job.status == "failed"
    assert result.outcomes[0].status == "failed"
    assert "还没有移入回收站" in result.outcomes[0].reason


def test_purge_cascades_tags_folders_notes_attachments_and_blob(db, library_id, blob_store):
    work_id = create_work(db, library_id=library_id, title="要删的文献", authors=(Person(family="X"),)).id
    tag = create_tag(db, library_id=library_id, name="临时标签")
    folder = create_folder(db, library_id=library_id, name="临时文件夹")
    bulk_add_tag(db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id], tag_id=tag.id)
    bulk_add_to_folder(db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id], folder_id=folder.id)
    set_note(db, library_id=library_id, work_id=work_id, content="一些笔记")
    put_result = blob_store.put(b"pdf bytes")
    create_attachment(
        db, library_id=library_id, work_id=work_id, filename="a.pdf",
        digest=put_result.digest, size=put_result.blob.size,
    )

    bulk_soft_delete(db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id])
    result = purge_works(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id], blob_store=blob_store
    )

    assert result.job.status == "succeeded"
    assert list_tags_for_work(db, work_id) == []
    assert list_folders_for_work(db, work_id) == []
    assert get_note(db, work_id) is None
    assert not blob_store.exists(put_result.digest)
    with pytest.raises(WorkNotFound):
        get_work(db, work_id, include_deleted=True)
    # 标签/文件夹本身没被删，只是解除了和这篇文献的关联
    assert get_tag(db, tag.id).id == tag.id


def test_purge_keeps_shared_blob_when_another_attachment_still_references_it(db, library_id, blob_store):
    work1_id = create_work(db, library_id=library_id, title="文献一").id
    work2_id = create_work(db, library_id=library_id, title="文献二").id
    put_result = blob_store.put(b"shared pdf bytes")
    create_attachment(
        db, library_id=library_id, work_id=work1_id, filename="shared.pdf",
        digest=put_result.digest, size=put_result.blob.size,
    )
    create_attachment(
        db, library_id=library_id, work_id=work2_id, filename="shared.pdf",
        digest=put_result.digest, size=put_result.blob.size,
    )

    bulk_soft_delete(db, account_id=ACCOUNT, library_id=library_id, work_ids=[work1_id])
    purge_works(db, account_id=ACCOUNT, library_id=library_id, work_ids=[work1_id], blob_store=blob_store)

    assert blob_store.exists(put_result.digest)  # work2 还引用着


# ── 复制一份 ─────────────────────────────────────────────────────────────


def test_duplicating_a_work_from_another_library_is_rejected(db, library_id, work_id):
    other = create_library(db, owner_account_id=ACCOUNT, name="别人的库")

    with pytest.raises(ValueError):
        duplicate_one_work(db, library_id=other.id, work_id=work_id)


# ── 撤掉 AI 加的标签 ─────────────────────────────────────────────────────


def test_bulk_remove_ai_tags_only_takes_the_ai_ones(db, library_id):
    work = create_work(db, library_id=library_id, title="A").id
    mine = create_tag(db, library_id=library_id, name="mine")
    theirs = create_tag(db, library_id=library_id, name="theirs")
    add_tag_to_work(db, library_id=library_id, work_id=work, tag_id=mine.id)
    add_tag_to_work(db, library_id=library_id, work_id=work, tag_id=theirs.id, origin="ai")

    result = bulk_remove_ai_tags(db, account_id=ACCOUNT, library_id=library_id, work_ids=[work])

    assert result.job.counts == {"total": 1, "done": 1, "failed": 0}
    assert [t.name for t in list_tags_for_work(db, work)] == ["mine"]


def test_duplicating_a_work_carries_the_tag_origin_over(db, library_id):
    """★ 复制一下不该把 AI 贴的标签洗成人工的。"""
    work = create_work(db, library_id=library_id, title="A").id
    mine = create_tag(db, library_id=library_id, name="mine")
    theirs = create_tag(db, library_id=library_id, name="theirs")
    add_tag_to_work(db, library_id=library_id, work_id=work, tag_id=mine.id)
    add_tag_to_work(db, library_id=library_id, work_id=work, tag_id=theirs.id, origin="ai")

    copy = duplicate_one_work(db, library_id=library_id, work_id=work)

    assert {link.tag_id: link.origin for link in list_work_tags(db, copy.id)} == {
        mine.id: "manual",
        theirs.id: "ai",
    }


# ── 停用的标签打不上（2026-10-22，§46.9②）──────────────────────────────


def test_duplicating_a_work_carries_a_disabled_tag_along(db, library_id, work_id):
    """★ "搬关联"的那几处必须看得见停用的，否则**静默丢数据**。

    复制一篇文献时漏掉停用的那几个关联，用户把标签启用回来才会发现副本上少了
    东西——而那时已经没法分清是漏了还是本来就没有。
    """
    tag = create_tag(db, library_id=library_id, name="甲")
    add_tag_to_work(db, library_id=library_id, work_id=work_id, tag_id=tag.id)
    set_tag_enabled(db, tag.id, enabled=False)

    copy = duplicate_one_work(db, library_id=library_id, work_id=work_id)

    assert [t.name for t in list_tags_for_work(db, copy.id, include_disabled=True)] == ["甲"]
