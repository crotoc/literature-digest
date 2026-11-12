import pytest

from caps.bibformats import Person
from caps.template import UnknownPlaceholder
from domain.attachments import get_attachment, list_attachments_for_work
from domain.jobs import list_child_jobs
from domain.libraries import create_library
from domain.works import create_work
from features.uploading import (
    JOB_KIND_RENAME,
    FilenameConflict,
    UploadInput,
    UploadRejected,
    add_naming_template,
    download_attachment,
    edit_naming_template,
    enqueue_rename_to_template,
    last_rename_job,
    pending_rename_job,
    preview_naming,
    remove_attachment,
    rename_attachment_to_template,
    resolve_naming_template,
    run_rename_job,
    upload_batch,
    upload_file,
    validate_naming_pattern,
)

ACCOUNT = 1

PDF_BYTES = b"%PDF-1.4\n%fake pdf content for tests\n%%EOF"
TEXT_BYTES = b"hello, this is plain text, not a pdf"


# ── upload_file：基本成功路径 ────────────────────────────────────────────


def test_upload_file_creates_attachment(db, library_id, work_id, blob_store):
    attachment = upload_file(
        db, library_id=library_id, work_id=work_id, filename="paper.pdf",
        content=PDF_BYTES, blob_store=blob_store,
    )
    assert attachment.filename == "paper.pdf"
    assert attachment.content_type == "application/pdf"
    assert attachment.size == len(PDF_BYTES)
    assert blob_store.exists(attachment.digest)


def test_upload_file_rejects_oversized(db, library_id, work_id, blob_store):
    with pytest.raises(UploadRejected):
        upload_file(
            db, library_id=library_id, work_id=work_id, filename="paper.pdf",
            content=PDF_BYTES, blob_store=blob_store, max_bytes=5,
        )


def test_upload_file_rejects_disallowed_media_type(db, library_id, work_id, blob_store):
    with pytest.raises(UploadRejected):
        upload_file(
            db, library_id=library_id, work_id=work_id, filename="notes.txt",
            content=TEXT_BYTES, blob_store=blob_store,
            allowed_media_types=frozenset({"application/pdf"}),
        )


def test_upload_file_rejects_cross_library_work(db, library_id, work_id, blob_store):
    other_library_id = create_library(db, owner_account_id=ACCOUNT, name="另一个库").id
    with pytest.raises(ValueError):
        upload_file(
            db, library_id=other_library_id, work_id=work_id, filename="paper.pdf",
            content=PDF_BYTES, blob_store=blob_store,
        )


# ── 重名策略 ─────────────────────────────────────────────────────────────


def test_upload_file_on_conflict_ask_raises(db, library_id, work_id, blob_store):
    upload_file(
        db, library_id=library_id, work_id=work_id, filename="paper.pdf",
        content=PDF_BYTES, blob_store=blob_store,
    )
    with pytest.raises(FilenameConflict):
        upload_file(
            db, library_id=library_id, work_id=work_id, filename="paper.pdf",
            content=PDF_BYTES, blob_store=blob_store, on_conflict="ask",
        )


def test_upload_file_on_conflict_rename_dedupes(db, library_id, work_id, blob_store):
    first = upload_file(
        db, library_id=library_id, work_id=work_id, filename="paper.pdf",
        content=PDF_BYTES, blob_store=blob_store,
    )
    second = upload_file(
        db, library_id=library_id, work_id=work_id, filename="paper.pdf",
        content=PDF_BYTES + b"more", blob_store=blob_store, on_conflict="rename",
    )
    assert first.filename == "paper.pdf"
    assert second.filename == "paper (1).pdf"


def test_upload_file_on_conflict_overwrite_replaces(db, library_id, work_id, blob_store):
    first = upload_file(
        db, library_id=library_id, work_id=work_id, filename="paper.pdf",
        content=PDF_BYTES, blob_store=blob_store,
    )
    second = upload_file(
        db, library_id=library_id, work_id=work_id, filename="paper.pdf",
        content=PDF_BYTES + b"more", blob_store=blob_store, on_conflict="overwrite",
    )
    remaining = list_attachments_for_work(db, work_id)
    assert len(remaining) == 1
    assert remaining[0].id == second.id
    assert not blob_store.exists(first.digest)  # 旧 blob 变孤儿后被删了
    assert blob_store.exists(second.digest)


def test_upload_file_on_conflict_overwrite_keeps_blob_if_identical_content(
    db, library_id, work_id, blob_store
):
    first = upload_file(
        db, library_id=library_id, work_id=work_id, filename="paper.pdf",
        content=PDF_BYTES, blob_store=blob_store,
    )
    upload_file(
        db, library_id=library_id, work_id=work_id, filename="paper.pdf",
        content=PDF_BYTES, blob_store=blob_store, on_conflict="overwrite",
    )
    # 新旧内容完全一样：同一个 digest 仍然被新行引用着，不该被当成孤儿删掉
    assert blob_store.exists(first.digest)


# ── 重命名模板 ───────────────────────────────────────────────────────────


def test_upload_file_naming_template_renders_from_work(db, library_id, blob_store):
    work = create_work(
        db, library_id=library_id, title="深度学习综述", year=2021,
        authors=(Person(family="张"),),
    )
    attachment = upload_file(
        db, library_id=library_id, work_id=work.id, filename="whatever-original-name.pdf",
        content=PDF_BYTES, blob_store=blob_store, naming_template="[firstauthor:1]_[year]",
    )
    assert attachment.filename == "张_2021.pdf"


def test_upload_file_falls_back_to_the_original_name_when_nothing_renders(db, library_id, blob_store):
    """模板里的占位一个都取不到值时退回用原始文件名。

    刚导进来、还没补元数据的文献常常如此（只有标题和 DOI）。不退回的话这个
    附件会叫 `.pdf`——下载下来认不出是什么。
    """
    work = create_work(db, library_id=library_id, title="只有标题")
    attachment = upload_file(
        db, library_id=library_id, work_id=work.id, filename="keep-me.pdf",
        content=PDF_BYTES, blob_store=blob_store, naming_template="[firstauthor]_[year]",
    )
    assert attachment.filename == "keep-me.pdf"


def test_upload_file_tidies_the_gap_a_missing_placeholder_leaves(db, library_id, blob_store):
    """只缺一个占位时**不**退回原名，而是把空段留下的分隔符收掉。

    `caps/template` 渲染出 `_2021_` 这种形状（第一个占位空了），
    `tidy_separators` 收成 `2021`。
    """
    work = create_work(db, library_id=library_id, title="没有作者", year=2021)
    attachment = upload_file(
        db, library_id=library_id, work_id=work.id, filename="x.pdf",
        content=PDF_BYTES, blob_store=blob_store, naming_template="[firstauthor]_[year]",
    )
    assert attachment.filename == "2021.pdf"


def test_upload_file_can_use_the_wider_vocabulary(db, library_id, blob_store):
    """2026-10-23 起词表从 3 个占位扩到 12 个（`caps/bibformats.NAMING_KEYS`），
    这条锚定"期刊/卷/期"这些新占位真的能在上传改名时填出来——它们在
    `WorkDTO` 上本来就有，只是原来那份 `_naming_values` 没列。
    """
    work = create_work(
        db, library_id=library_id, title="A Title", year=2026,
        container_title="Nat Methods", volume="23", issue="4",
        authors=(Person(family="Chen"),),
    )
    attachment = upload_file(
        db, library_id=library_id, work_id=work.id, filename="x.pdf",
        content=PDF_BYTES, blob_store=blob_store,
        naming_template="[Journal]-[volume]([issue])-[FIRSTAUTHOR]",
    )
    assert attachment.filename == "Nat Methods-23(4)-CHEN.pdf"


# ── 命名模板那张表（多条、一条生效）──────────────────────────────────────


def test_the_first_template_becomes_the_active_one(db):
    """"加第一条就直接生效"是本模块的产品决定（和 `features/fulltext.add_proxy`
    一样）：用户刚建的时候手上只有这一条，还要再点一次"设为生效"是白要一步。
    """
    assert resolve_naming_template(db, account_id=ACCOUNT) is None

    first = add_naming_template(db, account_id=ACCOUNT, name="按作者年份",
                                pattern="[firstauthor:1]_[year]_[title:30]")
    assert first.is_active is True
    assert resolve_naming_template(db, account_id=ACCOUNT) == "[firstauthor:1]_[year]_[title:30]"

    # 第二条**不**抢生效
    second = add_naming_template(db, account_id=ACCOUNT, name="按期刊", pattern="[journal]_[year]")
    assert second.is_active is False
    assert resolve_naming_template(db, account_id=ACCOUNT) == "[firstauthor:1]_[year]_[title:30]"


def test_editing_the_active_template_changes_what_upload_uses(db):
    row = add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[year]")
    edit_naming_template(db, template_id=row.id, name="A", pattern="[year]_[title:10]")
    assert resolve_naming_template(db, account_id=ACCOUNT) == "[year]_[title:10]"


def test_a_pattern_with_an_unknown_placeholder_is_rejected_when_it_is_saved(db):
    """在**保存那一刻**就拒，而不是等几天后上传附件时才发现名字写错了。"""
    with pytest.raises(UnknownPlaceholder):
        validate_naming_pattern("[not_a_real_field]")
    with pytest.raises(UnknownPlaceholder):
        add_naming_template(db, account_id=ACCOUNT, name="坏的", pattern="[nope]")
    with pytest.raises(ValueError):
        validate_naming_pattern("   ")
    # 一条都没落下来
    assert resolve_naming_template(db, account_id=ACCOUNT) is None


def test_preview_renders_a_fake_record_so_patterns_can_be_compared(db):
    """用假数据是因为用户填模板时手上没有文献；一条固定的示例让几条模板
    的效果可以横着比。"""
    assert preview_naming("[firstauthor]_[year]") == "chen_2026.pdf"
    assert preview_naming("[Journal] [volume]") == "Nat Methods 23.pdf"
    with pytest.raises(UnknownPlaceholder):
        preview_naming("[nope]")


# ── download / remove ───────────────────────────────────────────────────


def test_download_attachment_returns_bytes(db, library_id, work_id, blob_store):
    attachment = upload_file(
        db, library_id=library_id, work_id=work_id, filename="paper.pdf",
        content=PDF_BYTES, blob_store=blob_store,
    )
    dto, stream = download_attachment(db, attachment.id, blob_store=blob_store)
    assert dto.id == attachment.id
    assert stream.read() == PDF_BYTES


def test_remove_attachment_deletes_blob_when_orphaned(db, library_id, work_id, blob_store):
    attachment = upload_file(
        db, library_id=library_id, work_id=work_id, filename="paper.pdf",
        content=PDF_BYTES, blob_store=blob_store,
    )
    remove_attachment(db, attachment.id, blob_store=blob_store)
    assert not blob_store.exists(attachment.digest)
    assert list_attachments_for_work(db, work_id) == []


def test_remove_attachment_keeps_blob_when_still_referenced(db, library_id, work_id, blob_store):
    work2_id = create_work(db, library_id=library_id, title="另一篇").id
    a1 = upload_file(
        db, library_id=library_id, work_id=work_id, filename="shared.pdf",
        content=PDF_BYTES, blob_store=blob_store,
    )
    a2 = upload_file(
        db, library_id=library_id, work_id=work2_id, filename="shared.pdf",
        content=PDF_BYTES, blob_store=blob_store,
    )
    assert a1.digest == a2.digest  # 内容寻址，同内容共享一个 digest

    remove_attachment(db, a1.id, blob_store=blob_store)
    assert blob_store.exists(a2.digest)  # 另一条还引用着，blob 不能删


# ── upload_batch：瞬时批量，只有失败项建子 job ──────────────────────────


def test_upload_batch_all_succeed(db, library_id, work_id, blob_store):
    files = [
        UploadInput(filename="a.pdf", content=PDF_BYTES),
        UploadInput(filename="b.pdf", content=PDF_BYTES + b"x"),
    ]
    result = upload_batch(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_id,
        files=files, blob_store=blob_store,
    )
    assert result.job.status == "succeeded"
    assert result.job.counts == {"total": 2, "created": 2, "failed": 0}
    assert [o.status for o in result.outcomes] == ["created", "created"]
    assert list_child_jobs(db, result.job.id) == []  # 全成功，不建子行


def test_upload_batch_isolates_per_file_failure_and_records_child_job(db, library_id, work_id, blob_store):
    files = [
        UploadInput(filename="good.pdf", content=PDF_BYTES),
        UploadInput(filename="bad.txt", content=TEXT_BYTES),
    ]
    result = upload_batch(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_id, files=files, blob_store=blob_store,
        allowed_media_types=frozenset({"application/pdf"}),
    )
    assert result.job.status == "failed"
    assert result.job.counts == {"total": 2, "created": 1, "failed": 1}
    statuses = {o.filename: o.status for o in result.outcomes}
    assert statuses == {"good.pdf": "created", "bad.txt": "failed"}

    children = list_child_jobs(db, result.job.id)
    assert len(children) == 1
    assert children[0].status == "failed"
    assert children[0].reason is not None


def test_upload_batch_rejects_cross_library_work_before_creating_job(db, library_id, work_id, blob_store):
    other_library_id = create_library(db, owner_account_id=ACCOUNT, name="另一个库").id
    with pytest.raises(ValueError):
        upload_batch(
            db, account_id=ACCOUNT, library_id=other_library_id, work_id=work_id,
            files=[UploadInput(filename="a.pdf", content=PDF_BYTES)], blob_store=blob_store,
        )


def test_upload_batch_preserves_rel_path_per_file(db, library_id, work_id, blob_store):
    files = [UploadInput(filename="a.pdf", content=PDF_BYTES, rel_path="subdir/a.pdf")]
    result = upload_batch(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_id,
        files=files, blob_store=blob_store,
    )
    attachment_id = result.outcomes[0].attachment_id
    assert get_attachment(db, attachment_id).rel_path == "subdir/a.pdf"


# ── 按模板重整已有附件的名字 ─────────────────────────────────────────────
#
# 用户 2026-10-27：「我们需要在模板那个地方加一个更新的按钮，如果我选择了新模板，
# 要对所有已经存在的文件进行改名。背景里面做，局部刷新，显示成功时间。」


def _run(db, job):
    """把排好队的那条 job 推到 running 再跑——worker 真实的两步，测试里照做。"""
    from domain.jobs import transition
    return run_rename_job(db, transition(db, job.id, "running", allowed={"queued": {"running"}}))


def _attach(db, blob_store, *, library_id, work_id, filename, content=PDF_BYTES,
            naming_template=None):
    return upload_file(
        db, library_id=library_id, work_id=work_id, filename=filename,
        content=content, blob_store=blob_store, naming_template=naming_template,
    )


def test_upload_remembers_the_name_the_user_uploaded_even_after_renaming_on_the_way_in(
    db, library_id, blob_store
):
    """★ 这条是整件事的地基：进来时就改过名的附件，原名必须留着。"""
    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    attachment = _attach(db, blob_store, library_id=library_id, work_id=work.id,
                         filename="scan001.pdf", naming_template="[firstauthor:1]_[year]")
    assert attachment.filename == "张_2021.pdf"
    assert attachment.original_filename == "scan001.pdf"


def test_renaming_applies_the_template_that_was_active_when_the_button_was_pressed(
    db, library_id, blob_store
):
    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    _attach(db, blob_store, library_id=library_id, work_id=work.id, filename="scan001.pdf")
    add_naming_template(db, account_id=ACCOUNT, name="按作者年份", pattern="[firstauthor:1]_[year]")

    job = _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    assert job.status == "succeeded"
    assert job.counts == {"total": 1, "renamed": 1, "unchanged": 0, "failed": 0}
    assert list_attachments_for_work(db, work.id)[0].filename == "张_2021.pdf"


def test_renaming_recomputes_from_the_original_name_not_from_the_current_one(
    db, library_id, blob_store
):
    """★ 换一条模板再点一次，结果必须只由**新模板 + 原名**决定。

    从当前名字重算的话，第二套模板会套在第一套的产物上。
    """
    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    _attach(db, blob_store, library_id=library_id, work_id=work.id, filename="scan001.pdf")

    first = add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")
    _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))
    assert list_attachments_for_work(db, work.id)[0].filename == "张_2021.pdf"

    edit_naming_template(db, template_id=first.id, name="A", pattern="[year]_[title:4]")
    _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    attachment = list_attachments_for_work(db, work.id)[0]
    assert attachment.filename == "2021_深度学习.pdf"
    assert attachment.original_filename == "scan001.pdf"


def test_clearing_the_active_template_and_rerunning_restores_the_uploaded_names(
    db, library_id, blob_store
):
    """★ 这就是撤销。「模板选错了」之所以可撤销，就是因为原名一直存着。"""
    from domain.naming import clear_active_naming_template

    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    _attach(db, blob_store, library_id=library_id, work_id=work.id, filename="scan001.pdf")
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")
    _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))
    assert list_attachments_for_work(db, work.id)[0].filename == "张_2021.pdf"

    clear_active_naming_template(db, account_id=ACCOUNT)
    job = _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    assert job.status == "succeeded"
    assert list_attachments_for_work(db, work.id)[0].filename == "scan001.pdf"


def test_two_attachments_on_one_work_that_render_the_same_name_get_deduped(
    db, library_id, blob_store
):
    """同一篇的两个附件套同一条模板会渲染出同一个名字。加 `(2)`，不覆盖、不报错。"""
    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    _attach(db, blob_store, library_id=library_id, work_id=work.id, filename="a.pdf")
    _attach(db, blob_store, library_id=library_id, work_id=work.id, filename="b.pdf",
            content=PDF_BYTES + b"different")
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")

    job = _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    names = sorted(a.filename for a in list_attachments_for_work(db, work.id))
    #: `(1)` 不是 `(2)`——和上传时撞名用的是同一个 `_dedupe_filename`，
    #: 两条路的编号方式必须一样，不然同一个库里会出现两套命名习惯。
    assert names == ["张_2021 (1).pdf", "张_2021.pdf"]
    assert job.counts["renamed"] == 2


def test_rerunning_the_same_template_renames_nothing_and_says_so(db, library_id, blob_store):
    """★ 幂等：已经是目标名字的不算「改了」。不然界面上每次都报「改了 128 个」，
    那个数字就不再回答任何问题。"""
    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    _attach(db, blob_store, library_id=library_id, work_id=work.id, filename="scan001.pdf")
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")
    _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    job = _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    assert job.counts == {"total": 1, "renamed": 0, "unchanged": 1, "failed": 0}


def test_renaming_covers_every_library_the_account_owns(db, blob_store):
    """用户选的是「整个账号所有文库」。"""
    lib_a = create_library(db, owner_account_id=ACCOUNT, name="库 A").id
    lib_b = create_library(db, owner_account_id=ACCOUNT, name="库 B").id
    work_a = create_work(db, library_id=lib_a, title="甲文", year=2020,
                         authors=(Person(family="李"),))
    work_b = create_work(db, library_id=lib_b, title="乙文", year=2022,
                         authors=(Person(family="王"),))
    _attach(db, blob_store, library_id=lib_a, work_id=work_a.id, filename="a.pdf")
    _attach(db, blob_store, library_id=lib_b, work_id=work_b.id, filename="b.pdf",
            content=PDF_BYTES + b"x")
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")

    job = _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    assert job.counts["total"] == 2
    assert list_attachments_for_work(db, work_a.id)[0].filename == "李_2020.pdf"
    assert list_attachments_for_work(db, work_b.id)[0].filename == "王_2022.pdf"


def test_renaming_does_not_touch_another_accounts_attachments(db, library_id, blob_store):
    other_lib = create_library(db, owner_account_id=ACCOUNT + 99, name="别人的库").id
    other_work = create_work(db, library_id=other_lib, title="别人的文献", year=2019,
                             authors=(Person(family="赵"),))
    _attach(db, blob_store, library_id=other_lib, work_id=other_work.id, filename="theirs.pdf")
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")

    job = _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    assert job.counts["total"] == 0
    assert list_attachments_for_work(db, other_work.id)[0].filename == "theirs.pdf"


def test_renaming_keeps_the_bytes_and_the_extension(db, library_id, blob_store):
    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    attachment = _attach(db, blob_store, library_id=library_id, work_id=work.id,
                         filename="scan001.pdf")
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")
    _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    after = get_attachment(db, attachment.id)
    assert after.filename.endswith(".pdf")
    assert after.digest == attachment.digest
    assert blob_store.exists(after.digest)
    _, stream = download_attachment(db, attachment.id, blob_store=blob_store)
    assert stream.read() == PDF_BYTES


def test_an_attachment_whose_work_is_gone_counts_as_failed_not_silently_skipped(
    db, library_id, blob_store
):
    """悬空的附件记录是个该被看见的问题，不是「这条跳过就好」。"""
    from domain.works import purge_work

    work = create_work(db, library_id=library_id, title="马上要没了", year=2021,
                       authors=(Person(family="张"),))
    _attach(db, blob_store, library_id=library_id, work_id=work.id, filename="a.pdf")
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")
    purge_work(db, work.id)

    job = _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    assert job.status == "failed"
    assert job.counts == {"total": 1, "renamed": 0, "unchanged": 0, "failed": 1}


def test_enqueue_returns_a_queued_job_of_the_registered_kind(db):
    job = enqueue_rename_to_template(db, account_id=ACCOUNT)
    assert job.kind == JOB_KIND_RENAME
    assert job.status == "queued"
    assert job.counts == {"total": 0, "renamed": 0, "unchanged": 0, "failed": 0}


def test_the_template_is_frozen_into_the_payload_at_enqueue_time(db, library_id, blob_store):
    """★ 排队期间用户又换了一条模板，跑的仍然是他点按钮时看到的那一条。"""
    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    _attach(db, blob_store, library_id=library_id, work_id=work.id, filename="scan001.pdf")
    first = add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")

    job = enqueue_rename_to_template(db, account_id=ACCOUNT)
    edit_naming_template(db, template_id=first.id, name="A", pattern="[year]_[title:4]")
    _run(db, job)

    assert list_attachments_for_work(db, work.id)[0].filename == "张_2021.pdf"


def test_pending_job_is_visible_while_queued_and_gone_once_it_finishes(db):
    assert pending_rename_job(db, account_id=ACCOUNT) is None
    job = enqueue_rename_to_template(db, account_id=ACCOUNT)
    assert pending_rename_job(db, account_id=ACCOUNT).id == job.id

    _run(db, job)

    assert pending_rename_job(db, account_id=ACCOUNT) is None


def test_last_successful_run_is_where_the_success_line_comes_from(db, library_id, blob_store):
    """★ 「上次成功 … · 改了 N 个」整句话从这条 job 算出来，没有第二个住处。"""
    assert last_rename_job(db, account_id=ACCOUNT) is None

    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    _attach(db, blob_store, library_id=library_id, work_id=work.id, filename="scan001.pdf")
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")
    _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    last = last_rename_job(db, account_id=ACCOUNT)
    assert last is not None
    assert last.finished_at is not None
    assert last.counts["renamed"] == 1


def test_a_failed_run_does_not_become_the_last_success(db, library_id, blob_store):
    from domain.works import purge_work

    work = create_work(db, library_id=library_id, title="马上要没了", year=2021)
    _attach(db, blob_store, library_id=library_id, work_id=work.id, filename="a.pdf")
    purge_work(db, work.id)

    job = _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    assert job.status == "failed"
    assert last_rename_job(db, account_id=ACCOUNT) is None


def test_one_account_does_not_see_another_accounts_runs(db):
    enqueue_rename_to_template(db, account_id=ACCOUNT)
    assert pending_rename_job(db, account_id=ACCOUNT + 99) is None


def test_renaming_leaves_libraries_shared_with_me_alone(db, blob_store):
    """★ 别人分享给我的库是**别人的**，我的命名模板不该越过去改他的文件名
    （用户 2026-10-27）。从那边拿东西导进我自己的库时才按我的模板改名，
    那条路在导入上。

    注意这和「别人账号的库」不是同一件事：那个我**看都看不见**，而这个我是
    成员、天天在用——正因为看得见，它才容易被一次"全账号"操作顺手改掉。
    """
    from domain.libraries import add_member

    mine = create_library(db, owner_account_id=ACCOUNT, name="我的库").id
    shared_with_me = create_library(db, owner_account_id=ACCOUNT + 99, name="别人分享的库").id
    add_member(db, library_id=shared_with_me, account_id=ACCOUNT,
               role="member", acting_account_id=ACCOUNT + 99)

    my_work = create_work(db, library_id=mine, title="我的文献", year=2020,
                          authors=(Person(family="李"),))
    their_work = create_work(db, library_id=shared_with_me, title="他的文献", year=2019,
                             authors=(Person(family="赵"),))
    _attach(db, blob_store, library_id=mine, work_id=my_work.id, filename="mine.pdf")
    _attach(db, blob_store, library_id=shared_with_me, work_id=their_work.id,
            filename="theirs.pdf", content=PDF_BYTES + b"x")
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")

    job = _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    assert job.counts["total"] == 1, "只该数我自己库里那一个"
    assert list_attachments_for_work(db, my_work.id)[0].filename == "李_2020.pdf"
    assert list_attachments_for_work(db, their_work.id)[0].filename == "theirs.pdf"


# ── 后置改名（2026-10-27）────────────────────────────────────────────────
#
# 用户：「单独给 uploading 里面写一个简单改名的代码…作为 uploading 模块的后置。」
# 给的是那些**不该认识命名模板**的入口用的（取全文落盘），由 app 层在拿到
# attachment_id 之后调。


def test_the_post_hook_renames_an_already_stored_attachment(db, library_id, blob_store):
    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    attachment = _attach(db, blob_store, library_id=library_id, work_id=work.id,
                         filename="2021-深度学习综述.pdf")
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")

    renamed = rename_attachment_to_template(db, attachment.id, account_id=ACCOUNT)

    assert renamed.filename == "张_2021.pdf"
    assert renamed.original_filename == "2021-深度学习综述.pdf"


def test_the_post_hook_does_nothing_when_no_template_is_active(db, library_id, blob_store):
    """★ 没配模板时**一个字都不能动**。顺手把它改回 original_filename 是错的
    ——那是「批量重整」那个按钮的职责，一个落盘钩子不该撤销用户做过的重整。

    ★ 这条测试必须让 `filename` 和 `original_filename` **不相等**才有意义：
    两者相等时"什么都不做"和"改回原名"结果一模一样，断言分辨不出来，于是
    变异不咬（2026-10-27 第一版就是这样，§39.J17）。所以先配一条模板改过名、
    再取消生效，然后才调它。
    """
    from domain.naming import clear_active_naming_template

    work = create_work(db, library_id=library_id, title="没配模板", year=2020,
                       authors=(Person(family="李"),))
    attachment = _attach(db, blob_store, library_id=library_id, work_id=work.id,
                         filename="scan001.pdf")
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")
    renamed = rename_attachment_to_template(db, attachment.id, account_id=ACCOUNT)
    assert renamed.filename == "李_2020.pdf" != renamed.original_filename

    clear_active_naming_template(db, account_id=ACCOUNT)
    unchanged = rename_attachment_to_template(db, attachment.id, account_id=ACCOUNT)

    assert unchanged.filename == "李_2020.pdf", "没配模板不等于撤销上一次重整"
    assert unchanged.original_filename == "scan001.pdf"


def test_the_post_hook_recomputes_from_the_original_name(db, library_id, blob_store):
    """★ 反复调是安全的：每次都从 original_filename 重算，不会一层层叠上去。

    ★ 判据选在「模板整条渲染成空 → 退回输入名」那一刻，因为**只有那一刻**
    "从原名算"和"从当前名字算"结果才不同：平时两者渲染出同一个串、后缀也
    一样，拿它做断言的话变异不咬（2026-10-27 第一版就是这样，§39.J17）。
    """
    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    attachment = _attach(db, blob_store, library_id=library_id, work_id=work.id,
                         filename="scan001.pdf")
    row = add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")
    first = rename_attachment_to_template(db, attachment.id, account_id=ACCOUNT)
    assert first.filename == "张_2021.pdf"

    #: 这篇文献没有 publisher，所以整条渲染成空 → 退回**输入名**。
    edit_naming_template(db, template_id=row.id, name="A", pattern="[publisher]")
    again = rename_attachment_to_template(db, attachment.id, account_id=ACCOUNT)

    assert again.filename == "scan001.pdf", "退回的该是原名，不是上一次渲染的结果"
    assert again.original_filename == "scan001.pdf"


def test_the_post_hook_dedupes_against_siblings_the_same_way_uploading_does(
    db, library_id, blob_store
):
    """撞名编号必须和上传那条路一致（都走 `_dedupe_filename`），不然同一个库
    里会出现两套命名习惯。"""
    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")
    first = _attach(db, blob_store, library_id=library_id, work_id=work.id,
                    filename="a.pdf", naming_template="[firstauthor:1]_[year]")
    assert first.filename == "张_2021.pdf"
    later = _attach(db, blob_store, library_id=library_id, work_id=work.id,
                    filename="b.pdf", content=PDF_BYTES + b"x")

    renamed = rename_attachment_to_template(db, later.id, account_id=ACCOUNT)

    assert renamed.filename == "张_2021 (1).pdf"


def test_the_post_hook_leaves_a_name_that_is_already_right_alone(db, library_id, blob_store):
    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    attachment = _attach(db, blob_store, library_id=library_id, work_id=work.id,
                         filename="scan001.pdf")
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")
    rename_attachment_to_template(db, attachment.id, account_id=ACCOUNT)

    again = rename_attachment_to_template(db, attachment.id, account_id=ACCOUNT)

    assert again.filename == "张_2021.pdf"
    assert len(list_attachments_for_work(db, work.id)) == 1


def test_one_accounts_template_does_not_rename_another_accounts_attachment(
    db, library_id, blob_store
):
    work = create_work(db, library_id=library_id, title="深度学习综述", year=2021,
                       authors=(Person(family="张"),))
    attachment = _attach(db, blob_store, library_id=library_id, work_id=work.id,
                         filename="scan001.pdf")
    add_naming_template(db, account_id=ACCOUNT + 99, name="别人的", pattern="[firstauthor:1]_[year]")

    unchanged = rename_attachment_to_template(db, attachment.id, account_id=ACCOUNT)

    assert unchanged.filename == "scan001.pdf"
