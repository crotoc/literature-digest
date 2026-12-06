import pytest

from domain.chat_threads.service import (
    ChatThreadNotFound,
    append_message,
    create_thread,
    delete_thread,
    get_thread,
    list_messages,
    list_threads_for_work,
    rename_thread,
)

WORK_A = 101
WORK_B = 102
ACCOUNT_A = 1
ACCOUNT_B = 2


# ── create_thread / get_thread ───────────────────────────────────────────


def test_create_thread_returns_the_dto(db):
    thread = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    assert thread.work_id == WORK_A
    assert thread.account_id == ACCOUNT_A


def test_get_thread_returns_it_for_the_owning_account(db):
    thread = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    found = get_thread(db, thread.id, account_id=ACCOUNT_A)
    assert found.id == thread.id


def test_get_thread_hides_other_accounts_threads(db):
    """按账号私有：别人的会话查不到，和"根本不存在"报的是同一个错，
    不区分"真没有"和"是别人的"——区分了就是在泄露别的账号的存在。"""
    thread = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    with pytest.raises(ChatThreadNotFound):
        get_thread(db, thread.id, account_id=ACCOUNT_B)


def test_get_thread_on_missing_id_raises_not_found(db):
    with pytest.raises(ChatThreadNotFound):
        get_thread(db, 999999, account_id=ACCOUNT_A)


# ── list_threads_for_work ────────────────────────────────────────────────


def test_list_threads_for_work_scopes_to_account_and_work(db):
    mine = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    create_thread(db, work_id=WORK_A, account_id=ACCOUNT_B)  # 别人的，同一篇
    create_thread(db, work_id=WORK_B, account_id=ACCOUNT_A)  # 我的，别的篇

    threads = list_threads_for_work(db, work_id=WORK_A, account_id=ACCOUNT_A)

    assert [t.id for t in threads] == [mine.id]


def test_list_threads_for_work_orders_by_most_recently_updated(db):
    first = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    second = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    append_message(db, first.id, role="user", content="又问一次")  # 顶一下 first 的 updated_at

    threads = list_threads_for_work(db, work_id=WORK_A, account_id=ACCOUNT_A)

    assert [t.id for t in threads] == [first.id, second.id]


# ── append_message / list_messages ───────────────────────────────────────


def test_append_message_and_list_messages_preserve_order(db):
    thread = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    append_message(db, thread.id, role="user", content="第一个问题")
    append_message(db, thread.id, role="assistant", content="第一个回答", citations=[{"page": 3}])

    messages = list_messages(db, thread.id)

    assert [m.content for m in messages] == ["第一个问题", "第一个回答"]
    assert messages[1].citations == [{"page": 3}]


def test_append_message_defaults_citations_to_empty_list(db):
    thread = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    message = append_message(db, thread.id, role="user", content="问题")
    assert message.citations == []


def test_append_message_bumps_thread_updated_at(db):
    thread = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    append_message(db, thread.id, role="user", content="问题")
    refreshed = get_thread(db, thread.id, account_id=ACCOUNT_A)
    assert refreshed.updated_at >= thread.updated_at


def test_append_message_on_missing_thread_raises_not_found(db):
    with pytest.raises(ChatThreadNotFound):
        append_message(db, 999999, role="user", content="问题")


# ── rename_thread ─────────────────────────────────────────────────────────


def test_rename_thread_sets_the_title(db):
    thread = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    renamed = rename_thread(db, thread.id, account_id=ACCOUNT_A, title="关于背景机制")
    assert renamed.title == "关于背景机制"
    assert get_thread(db, thread.id, account_id=ACCOUNT_A).title == "关于背景机制"


def test_rename_thread_with_blank_title_clears_it(db):
    """清空 = 把自定义名字撤了，不是存一个空字符串——列表那边要靠
    `title is None` 判断"该不该退回去显示算出来的标签"。"""
    thread = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    rename_thread(db, thread.id, account_id=ACCOUNT_A, title="先起个名字")
    cleared = rename_thread(db, thread.id, account_id=ACCOUNT_A, title="   ")
    assert cleared.title is None


def test_rename_thread_refuses_other_accounts_thread(db):
    thread = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    with pytest.raises(ChatThreadNotFound):
        rename_thread(db, thread.id, account_id=ACCOUNT_B, title="改一下")
    assert get_thread(db, thread.id, account_id=ACCOUNT_A).title is None


# ── delete_thread ─────────────────────────────────────────────────────────


def test_delete_thread_removes_it_and_its_messages(db):
    thread = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    append_message(db, thread.id, role="user", content="问题")

    delete_thread(db, thread.id, account_id=ACCOUNT_A)

    with pytest.raises(ChatThreadNotFound):
        get_thread(db, thread.id, account_id=ACCOUNT_A)
    assert list_messages(db, thread.id) == []


def test_delete_thread_refuses_other_accounts_thread(db):
    thread = create_thread(db, work_id=WORK_A, account_id=ACCOUNT_A)
    with pytest.raises(ChatThreadNotFound):
        delete_thread(db, thread.id, account_id=ACCOUNT_B)
    # 没删掉——还能被真正的主人查到
    assert get_thread(db, thread.id, account_id=ACCOUNT_A).id == thread.id
