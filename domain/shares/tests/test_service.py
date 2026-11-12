import pytest

from domain.shares.models import Share
from domain.shares.service import (
    MAX_SHARE_WORKS,
    EmptyShare,
    ShareNotFound,
    ShareTooLarge,
    create_share,
    find_share_by_token,
    list_share_work_ids,
    list_shares,
    revoke_share,
)

LIBRARY = 1
OTHER_LIBRARY = 2
ACCOUNT = 7
WORK_A = 101
WORK_B = 102


def _mint(db, *, library_id=LIBRARY, work_ids=(WORK_A,), **kw):
    return create_share(db, library_id=library_id, account_id=ACCOUNT, work_ids=work_ids, **kw)


# ── 铸造 ─────────────────────────────────────────────────────────────────


def test_create_share_returns_a_token_once_and_defaults_to_files_on_notes_off(db):
    """默认值照 Paperpile 实测：附件给、笔记不给。"""
    minted = _mint(db, work_ids=(WORK_A, WORK_B))

    assert minted.token.startswith("shr_")
    assert minted.share.work_count == 2
    assert minted.share.include_files is True
    assert minted.share.include_notes is False
    assert minted.share.is_active


def test_the_plaintext_token_is_never_stored(db):
    """入库的只能是哈希。

    这一条是整个分享功能的安全地基：数据库被看一眼（备份、日志、一次
    SELECT）不该等于拿到所有人的公开链接。
    """
    minted = _mint(db)

    row = db.get(Share, minted.share.id)
    assert minted.token not in (row.token_hash, row.token_prefix)
    assert row.token_hash != minted.token
    # 前缀是明文的头 12 个字符，这是刻意的（按它定位行），但它远不足以构造令牌。
    assert minted.token.startswith(row.token_prefix)
    assert len(row.token_prefix) < len(minted.token)


def test_every_mint_is_a_different_link(db):
    """同一批文献铸两次 = 两条互不相干的链接，撤一条不影响另一条。"""
    first = _mint(db)
    second = _mint(db)

    assert first.token != second.token
    revoke_share(db, share_id=first.share.id, library_id=LIBRARY)
    assert find_share_by_token(db, first.token) is None
    assert find_share_by_token(db, second.token) is not None


def test_sharing_nothing_is_refused(db):
    with pytest.raises(EmptyShare):
        _mint(db, work_ids=())


def test_sharing_more_than_the_cap_is_refused(db):
    """公开端点的护栏，不是产品口味——理由写在 MAX_SHARE_WORKS 上。"""
    with pytest.raises(ShareTooLarge):
        _mint(db, work_ids=tuple(range(1, MAX_SHARE_WORKS + 2)))

    # 正好等于上限是允许的（边界要钉住，不然改上限时容易差一）
    assert _mint(db, work_ids=tuple(range(1, MAX_SHARE_WORKS + 1))).share.work_count == MAX_SHARE_WORKS


def test_duplicate_work_ids_are_collapsed_and_order_is_kept(db):
    """公开页按这个顺序渲染，而调用方给的就是用户在列表里看到的顺序。"""
    minted = _mint(db, work_ids=(WORK_B, WORK_A, WORK_B))

    assert list_share_work_ids(db, minted.share.id) == [WORK_B, WORK_A]
    assert minted.share.work_count == 2


# ── 按令牌找回 ───────────────────────────────────────────────────────────


def test_find_by_token_round_trips(db):
    minted = _mint(db, work_ids=(WORK_A, WORK_B))

    found = find_share_by_token(db, minted.token)

    assert found is not None
    assert found.id == minted.share.id
    assert found.work_count == 2


@pytest.mark.parametrize("bad", ["", "shr_nope", "完全不是令牌"])
def test_a_token_that_does_not_exist_is_just_none(db, bad):
    _mint(db)
    assert find_share_by_token(db, bad) is None


def test_a_revoked_link_is_indistinguishable_from_one_that_never_existed(db):
    """两种情况必须给出一模一样的回答。

    区分开的话，任何人都能拿一堆令牌来探测"哪些曾经存在过"。
    """
    minted = _mint(db)
    revoke_share(db, share_id=minted.share.id, library_id=LIBRARY)

    assert find_share_by_token(db, minted.token) is None
    assert find_share_by_token(db, "shr_从来没有过的令牌") is None


def test_a_token_whose_prefix_collides_still_has_to_match_the_hash(db):
    """前缀只用来定位行，判定靠哈希——前缀撞上了也不能放行。"""
    minted = _mint(db)
    row = db.get(Share, minted.share.id)
    impostor = Share(
        library_id=LIBRARY,
        account_id=ACCOUNT,
        token_prefix=row.token_prefix,  # 故意撞前缀
        token_hash="0" * 64,
    )
    db.add(impostor)
    db.flush()

    found = find_share_by_token(db, minted.token)

    assert found is not None
    assert found.id == minted.share.id  # 命中的是真正那条，不是撞前缀的


# ── 撤销 ─────────────────────────────────────────────────────────────────


def test_revoke_is_idempotent(db):
    minted = _mint(db)

    first = revoke_share(db, share_id=minted.share.id, library_id=LIBRARY)
    second = revoke_share(db, share_id=minted.share.id, library_id=LIBRARY)

    assert first.revoked_at is not None
    assert second.revoked_at == first.revoked_at  # 第二次不覆盖撤销时间


def test_revoking_someone_elses_share_looks_like_it_does_not_exist(db):
    minted = _mint(db)

    with pytest.raises(ShareNotFound):
        revoke_share(db, share_id=minted.share.id, library_id=OTHER_LIBRARY)

    assert find_share_by_token(db, minted.token) is not None  # 没被撤掉


# ── 列表 ─────────────────────────────────────────────────────────────────


def test_list_shares_is_newest_first_and_hides_revoked_by_default(db):
    older = _mint(db)
    newer = _mint(db, work_ids=(WORK_A, WORK_B))

    assert [s.id for s in list_shares(db, library_id=LIBRARY)] == [newer.share.id, older.share.id]

    revoke_share(db, share_id=newer.share.id, library_id=LIBRARY)
    assert [s.id for s in list_shares(db, library_id=LIBRARY)] == [older.share.id]
    assert len(list_shares(db, library_id=LIBRARY, active_only=False)) == 2


def test_list_shares_does_not_leak_other_libraries(db):
    _mint(db, library_id=OTHER_LIBRARY)
    mine = _mint(db, library_id=LIBRARY)

    assert [s.id for s in list_shares(db, library_id=LIBRARY)] == [mine.share.id]


def test_work_counts_are_per_share(db):
    one = _mint(db, work_ids=(WORK_A,))
    two = _mint(db, work_ids=(WORK_A, WORK_B))

    counts = {s.id: s.work_count for s in list_shares(db, library_id=LIBRARY)}

    assert counts == {one.share.id: 1, two.share.id: 2}
