import pytest

from caps.bibformats import Person
from domain.attachments import list_attachments_for_work
from domain.jobs import list_child_jobs
from domain.libraries import create_library
from domain.works import create_work, get_work, soft_delete_work
from features.uploading import (
    FilenameConflict,
    UploadInput,
    UploadRejected,
    add_naming_template,
    edit_naming_template,
    enqueue_rename_to_template,
    remove_attachment,
    rename_attachment_to_template,
    render_path,
    resolve_naming_template,
    run_rename_job,
    upload_batch,
    upload_file,
)
from features.uploading.service import _naming_record
from infra.db import bind_account, bind_library, new_routed_memory_factory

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


# ── download / remove ───────────────────────────────────────────────────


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
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]",
                        other_pattern="[firstauthor:1]_[year]")

    job = _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    names = sorted(a.filename for a in list_attachments_for_work(db, work.id))
    #: `(1)` 不是 `(2)`——和上传时撞名用的是同一个 `_dedupe_filename`，
    #: 两条路的编号方式必须一样，不然同一个库里会出现两套命名习惯。
    assert names == ["张_2021 (1).pdf", "张_2021.pdf"]
    assert job.counts["renamed"] == 2


def test_renaming_does_not_touch_another_accounts_attachments(db, library_id, blob_store):
    other_lib = create_library(db, owner_account_id=ACCOUNT + 99, name="别人的库").id
    other_work = create_work(db, library_id=other_lib, title="别人的文献", year=2019,
                             authors=(Person(family="赵"),))
    _attach(db, blob_store, library_id=other_lib, work_id=other_work.id, filename="theirs.pdf")
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern="[firstauthor:1]_[year]")

    job = _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))

    assert job.counts["total"] == 0
    assert list_attachments_for_work(db, other_work.id)[0].filename == "theirs.pdf"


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


# ── 正文和其他附件两条模板 ───────────────────────────────────────────────

MAIN_PATTERN = "[FIRSTAUTHOR:1]/[Authors:1] [year] - [Title]"
OTHER_PATTERN = "[FIRSTAUTHOR:1]/[Authors:1] [year] - [Filename]"


def _paper(db, library_id, title="APOE and mRNA: a single-cell/atlas view"):
    return create_work(db, library_id=library_id, title=title, year=2026, authors=(Person(family="McDonald"),))


def test_main_pdf_and_other_attachments_use_their_own_pattern(db, library_id, blob_store):
    work = _paper(db, library_id)
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern=MAIN_PATTERN, other_pattern=OTHER_PATTERN)
    template = resolve_naming_template(db, account_id=ACCOUNT)
    first = upload_file(db, library_id=library_id, work_id=work.id, filename="download.pdf",
                        content=PDF_BYTES, blob_store=blob_store, naming_template=template)
    supplement = upload_file(db, library_id=library_id, work_id=work.id, filename="mmc1.txt",
                             content=TEXT_BYTES, blob_store=blob_store, naming_template=template)
    # 没标 main 的第一个 PDF 算正文；文件夹部分不进文件名；`/`、`:` 不会漏进名字
    assert first.filename == "McDonald 2026 - APOE and mRNA a single-cell atlas view.pdf"
    assert supplement.filename == "McDonald 2026 - mmc1.txt"
    assert render_path(MAIN_PATTERN, _naming_record(get_work(db, work.id)), "x.pdf").startswith("M/McDonald 2026 - ")
    job = _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))
    assert job.counts["renamed"] == 0 and job.counts["failed"] == 0


def test_empty_other_pattern_keeps_the_original_name_and_long_titles_are_cut(db, library_id, blob_store):
    work = _paper(db, library_id, title="very long words " * 30)
    add_naming_template(db, account_id=ACCOUNT, name="A", pattern=MAIN_PATTERN)
    _attach(db, blob_store, library_id=library_id, work_id=work.id, filename="a.pdf")
    _attach(db, blob_store, library_id=library_id, work_id=work.id, filename="b.pdf",
            content=PDF_BYTES + b"different")
    _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))
    main, other = sorted(list_attachments_for_work(db, work.id), key=lambda a: a.id)
    assert other.filename == "b.pdf"
    stem = main.filename.removesuffix(".pdf")
    assert len(stem.encode()) <= 200 and stem.endswith(("very", "long", "words"))


@pytest.mark.parametrize("pattern", ["/[year]", "[year]/", "a//[year]", "../[year]"])
def test_folder_separators_must_make_sense(db, pattern):
    with pytest.raises(ValueError):
        add_naming_template(db, account_id=ACCOUNT, name="A", pattern=pattern)


def test_rename_job_visits_every_library_when_each_has_its_own_database(blob_store):
    """分库后这个任务一度直接炸掉：没切到文库库就去查附件。"""
    with new_routed_memory_factory()() as db:
        bind_account(db, ACCOUNT)
        ids = []
        for name in ("甲", "乙"):
            library = create_library(db, owner_account_id=ACCOUNT, name=name).id
            bind_library(db, library)
            work = _paper(db, library, title=f"Paper {name}")
            _attach(db, blob_store, library_id=library, work_id=work.id, filename="a.pdf")
            if name == "乙":
                soft_delete_work(db, work.id)
            ids.append((library, work.id))
            db.commit()
        add_naming_template(db, account_id=ACCOUNT, name="A", pattern=MAIN_PATTERN)
        job = _run(db, enqueue_rename_to_template(db, account_id=ACCOUNT))
        assert (job.status, job.counts["renamed"], job.counts["failed"]) == ("succeeded", 2, 0)
        for library, work_id in ids:
            bind_library(db, library)
            assert list_attachments_for_work(db, work_id)[0].filename.startswith("McDonald 2026 - Paper ")
