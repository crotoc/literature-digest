"""features/sharing 的测试。

重点全在**越权**上：这是全站唯一一个不需要登录的内容页，所以每一条
"看不到"都要有测试钉着，不能靠"模板里没画那个链接"。
"""

import pytest

from domain.accounts import create_account
from domain.attachments import create_attachment
from domain.notes import set_note
from domain.shares import create_share, revoke_share
from domain.works import create_work, soft_delete_work
from features.sharing import attachment_in_share, open_share

LIBRARY = 1
OTHER_LIBRARY = 2


@pytest.fixture()
def account(db):
    return create_account(db, username="alice", email="alice@example.com", password="CorrectHorse9!")


def _work(db, title, *, library_id=LIBRARY):
    return create_work(db, library_id=library_id, title=title).id


def _attach(db, work_id, filename="paper.pdf", *, library_id=LIBRARY):
    return create_attachment(
        db,
        library_id=library_id,
        work_id=work_id,
        filename=filename,
        digest="d" * 64,
        size=10,
        content_type="application/pdf",
    ).id


def _share(db, account, work_ids, **kw):
    return create_share(db, library_id=LIBRARY, account_id=account.id, work_ids=work_ids, **kw)


# ── 能看到什么 ───────────────────────────────────────────────────────────


def test_open_share_keeps_the_order_the_link_was_minted_with(db, account):
    first, second = _work(db, "甲"), _work(db, "乙")
    minted = _share(db, account, (second, first))

    view = open_share(db, minted.token)

    assert [item.work.id for item in view.works] == [second, first]
    assert view.owner_name == "alice"


def test_the_owner_email_is_never_part_of_the_view(db, account):
    minted = _share(db, account, (_work(db, "甲"),))

    view = open_share(db, minted.token)

    assert "alice@example.com" not in repr(view)


def test_a_work_outside_the_link_is_not_visible(db, account):
    inside = _work(db, "分享的")
    _work(db, "没分享的")
    minted = _share(db, account, (inside,))

    view = open_share(db, minted.token)

    assert [item.work.id for item in view.works] == [inside]


def test_trashing_a_work_takes_it_off_every_link_already_out_there(db, account):
    """「我删了它」和「我还在对外公开它」不能同时成立。"""
    kept, trashed = _work(db, "留着"), _work(db, "删掉")
    minted = _share(db, account, (kept, trashed))

    soft_delete_work(db, trashed)

    assert [item.work.id for item in open_share(db, minted.token).works] == [kept]


def test_a_revoked_link_shows_nothing_at_all(db, account):
    minted = _share(db, account, (_work(db, "甲"),))

    revoke_share(db, share_id=minted.share.id, library_id=LIBRARY)

    assert open_share(db, minted.token) is None


def test_an_unknown_token_shows_nothing_at_all(db, account):
    _share(db, account, (_work(db, "甲"),))
    assert open_share(db, "shr_完全不是令牌") is None


# ── 两个开关 ─────────────────────────────────────────────────────────────


def test_files_off_means_the_attachments_are_not_even_fetched(db, account):
    work = _work(db, "甲")
    _attach(db, work)
    minted = _share(db, account, (work,), include_files=False)

    assert open_share(db, minted.token).works[0].attachments == ()


def test_files_on_lists_the_attachments(db, account):
    work = _work(db, "甲")
    attachment_id = _attach(db, work)
    minted = _share(db, account, (work,), include_files=True)

    assert [a.id for a in open_share(db, minted.token).works[0].attachments] == [attachment_id]


def test_notes_are_off_by_default(db, account):
    """默认值照 Paperpile 实测：笔记比书目数据私密得多，默认不给。"""
    work = _work(db, "甲")
    set_note(db, library_id=LIBRARY, work_id=work, content="我自己写的想法")
    minted = _share(db, account, (work,))

    assert minted.share.include_notes is False
    assert open_share(db, minted.token).works[0].note == ""


def test_notes_on_shows_the_note(db, account):
    work = _work(db, "甲")
    set_note(db, library_id=LIBRARY, work_id=work, content="我自己写的想法")
    minted = _share(db, account, (work,), include_notes=True)

    assert open_share(db, minted.token).works[0].note == "我自己写的想法"


# ── 附件这条路（页面上画不画链接挡不住任何人）─────────────────────────────


def test_an_attachment_of_a_shared_work_can_be_fetched(db, account):
    work = _work(db, "甲")
    attachment_id = _attach(db, work)
    minted = _share(db, account, (work,), include_files=True)

    found = attachment_in_share(db, token=minted.token, attachment_id=attachment_id)

    assert found is not None
    assert found[1].id == attachment_id


def test_files_off_blocks_the_attachment_url_too(db, account):
    """★ 关键：不能只在页面上不画下载链接就算数——地址猜得到也转发得了。"""
    work = _work(db, "甲")
    attachment_id = _attach(db, work)
    minted = _share(db, account, (work,), include_files=False)

    assert attachment_in_share(db, token=minted.token, attachment_id=attachment_id) is None


def test_an_attachment_of_a_work_outside_the_link_is_refused(db, account):
    """★ 关键：拿着一条合法链接去取**别的**文献的附件。"""
    shared, private = _work(db, "分享的"), _work(db, "没分享的")
    _attach(db, shared)
    private_attachment = _attach(db, private, filename="私人.pdf")
    minted = _share(db, account, (shared,), include_files=True)

    assert attachment_in_share(db, token=minted.token, attachment_id=private_attachment) is None


def test_trashing_the_work_also_closes_its_attachment_url(db, account):
    work = _work(db, "甲")
    attachment_id = _attach(db, work)
    minted = _share(db, account, (work,), include_files=True)

    soft_delete_work(db, work)

    assert attachment_in_share(db, token=minted.token, attachment_id=attachment_id) is None


def test_a_revoked_link_closes_its_attachment_urls(db, account):
    work = _work(db, "甲")
    attachment_id = _attach(db, work)
    minted = _share(db, account, (work,), include_files=True)

    revoke_share(db, share_id=minted.share.id, library_id=LIBRARY)

    assert attachment_in_share(db, token=minted.token, attachment_id=attachment_id) is None
