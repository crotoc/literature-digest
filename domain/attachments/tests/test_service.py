import pytest

from domain.attachments.service import (
    count_references,
    create_attachment,
    delete_attachment,
    get_attachment,
    list_attachments_for_library,
    rename_attachment,
    set_main_attachment,
)

LIBRARY = 1
WORK_A = 101
WORK_B = 102
DIGEST_PDF = "a" * 64
DIGEST_SUPPLEMENT = "b" * 64


def _make_attachment(db, *, work_id=WORK_A, filename="paper.pdf", digest=DIGEST_PDF, **kwargs):
    return create_attachment(
        db, library_id=LIBRARY, work_id=work_id, filename=filename, digest=digest, size=1024, **kwargs
    )


# ── create_attachment / get_attachment ───────────────────────────────────


def test_create_main_attachment_demotes_previous_main(db):
    first = _make_attachment(db, filename="v1.pdf", digest=DIGEST_PDF, role="main")
    second = _make_attachment(db, filename="v2.pdf", digest=DIGEST_SUPPLEMENT, role="main")

    assert get_attachment(db, first.id).role == "other"
    assert get_attachment(db, second.id).role == "main"


def test_main_role_is_per_work_not_global(db):
    """work A 的 main 不影响 work B 能不能也有自己的 main。"""
    a_main = _make_attachment(db, work_id=WORK_A, filename="a.pdf", digest=DIGEST_PDF, role="main")
    b_main = _make_attachment(db, work_id=WORK_B, filename="b.pdf", digest=DIGEST_SUPPLEMENT, role="main")

    assert get_attachment(db, a_main.id).role == "main"
    assert get_attachment(db, b_main.id).role == "main"


# ── set_main_attachment ───────────────────────────────────────────────────


def test_set_main_attachment_promotes_and_demotes(db):
    old_main = _make_attachment(db, filename="old.pdf", digest=DIGEST_PDF, role="main")
    other = _make_attachment(db, filename="other.pdf", digest=DIGEST_SUPPLEMENT, role="other")

    promoted = set_main_attachment(db, other.id)
    assert promoted.role == "main"
    assert get_attachment(db, old_main.id).role == "other"


# ── 引用计数 / delete_attachment ──────────────────────────────────────────


def test_delete_attachment_not_orphaned_when_others_reference_same_digest(db):
    a = _make_attachment(db, work_id=WORK_A, digest=DIGEST_PDF)
    _make_attachment(db, work_id=WORK_B, digest=DIGEST_PDF)

    orphaned = delete_attachment(db, a.id)
    assert orphaned is False
    assert count_references(db, DIGEST_PDF) == 1


def test_delete_attachment_orphaned_when_last_reference(db):
    a = _make_attachment(db, digest=DIGEST_PDF)

    orphaned = delete_attachment(db, a.id)
    assert orphaned is True
    assert count_references(db, DIGEST_PDF) == 0


# ── original_filename / rename_attachment / list_attachments_for_library ──
#
# 这一组回答的是「附件命名模板改了之后，已有附件怎么跟着改」（用户
# 2026-10-27）。改名只动文字，字节按 digest 存、不参与寻址。


def test_renaming_twice_still_remembers_the_name_it_arrived_with(db):
    """★ 重整是可以反复做的（用户换一条模板就再点一次）。每一次都必须从**原名**
    重算，所以原名在第二次之后也不能变成「上一次渲染的结果」。"""
    attachment = _make_attachment(db, filename="scan001.pdf")
    rename_attachment(db, attachment.id, filename="第一套模板.pdf")
    second = rename_attachment(db, attachment.id, filename="第二套模板.pdf")
    assert second.filename == "第二套模板.pdf"
    assert second.original_filename == "scan001.pdf"


def test_renaming_to_an_empty_name_is_refused(db):
    """空名字在列表里是一行空白、下载下来认不出是什么，**而且没有任何一步会
    报错**——所以在这里拒。"""
    attachment = _make_attachment(db, filename="scan001.pdf")
    with pytest.raises(ValueError):
        rename_attachment(db, attachment.id, filename="   ")
    assert get_attachment(db, attachment.id).filename == "scan001.pdf"


def test_listing_a_library_does_not_leak_another_librarys_attachments(db):
    mine = _make_attachment(db, filename="mine.pdf")
    create_attachment(db, library_id=LIBRARY + 1, work_id=WORK_A,
                      filename="theirs.pdf", digest=DIGEST_SUPPLEMENT, size=1)

    listed = list_attachments_for_library(db, library_id=LIBRARY)

    assert [row.id for row in listed] == [mine.id]
