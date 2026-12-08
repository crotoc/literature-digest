"""features/mail_delivery 的测试。

**不开真连接**：`check_mail_profile` / `send_mail` 都收一个 `transport=`，
测试里传一个记账用的桩。密码那条路走的是**真的加解密**（`caps/secrets` +
库里的 `secret_ciphertext`），因为"存进去的密码能原样取回来发出去"正是这一层
要保证的事，换成桩就什么都没验到。

2026-10-23 这个模块从"一个账号恰好一条"改成"多条、一条生效"，所以下面多出
一整节关于**挑哪一条**的测试——那是这一轮唯一的新语义。
"""

import pytest

from adapters.delivery.smtp import SmtpError
from domain.connections import ConnectionNotFound
from features.mail_delivery import (
    NO_MAIL_PROFILE_ERROR,
    MailNotConfigured,
    active_mail_profile,
    add_mail_profile,
    check_mail_profile,
    delete_mail_profile,
    list_mail_profiles,
    send_mail,
    set_active_mail_profile,
    set_mail_profile_enabled,
    update_mail_profile,
)

ACCOUNT = 1
OTHER_ACCOUNT = 2


class _FakeServer:
    def __init__(self, fail_on=None):
        self.fail_on = fail_on
        self.opened = None
        self.logged_in_as = None
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        pass

    def login(self, username, password):
        if self.fail_on == "login":
            raise SmtpError("535 认证失败")
        self.logged_in_as = (username, password)

    def send_message(self, message):
        if self.fail_on == "send":
            raise SmtpError("550 被拒")
        self.sent.append(message)


def _transport(server):
    def factory(host, port, security):
        server.opened = (host, port, security)
        return server

    return factory


def _add(db, account_id=ACCOUNT, **overrides):
    kwargs = {
        "name": "",
        "host": "smtp.example.org",
        "port": 587,
        "username": "me@example.org",
        "from_addr": "me@example.org",
        "security": "starttls",
        "password": "app-password",
    }
    kwargs.update(overrides)
    return add_mail_profile(db, account_id=account_id, **kwargs)


def _update(db, profile_id, account_id=ACCOUNT, **overrides):
    """改一条。**那五个 config 字段必填**（它们是整体替换，漏传就是 TypeError），
    所以这里把它们一次凑齐——每个调用点手写一遍必然漏一个。"""
    kwargs = {
        "host": "smtp.example.org",
        "port": 587,
        "username": "me@example.org",
        "from_addr": "me@example.org",
        "security": "starttls",
    }
    kwargs.update(overrides)
    return update_mail_profile(db, account_id=account_id, profile_id=profile_id, **kwargs)


def _row(db, profile_id):
    return next(r for r in list_mail_profiles(db, ACCOUNT) if r.id == profile_id)


# ── 存配置 ───────────────────────────────────────────────────────────────


def test_touching_someone_elses_profile_is_refused(db):
    """不属于这个账号就当它不存在——**不区分「没有」和「不是你的」**。"""
    theirs = _add(db, account_id=OTHER_ACCOUNT)
    for call in (
        lambda: _update(db, theirs.id, host="h"),
        lambda: set_mail_profile_enabled(db, account_id=ACCOUNT, profile_id=theirs.id, enabled=False),
        lambda: set_active_mail_profile(db, account_id=ACCOUNT, profile_id=theirs.id),
        lambda: delete_mail_profile(db, account_id=ACCOUNT, profile_id=theirs.id),
        lambda: check_mail_profile(db, account_id=ACCOUNT, profile_id=theirs.id),
    ):
        with pytest.raises(ConnectionNotFound):
            call()


# ── 改配置 ───────────────────────────────────────────────────────────────


def test_updating_keeps_the_stored_password_when_none_is_given(db):
    """★ 设置页那个密码框永远是空的（我们永不回填密码），所以"没填"必须等于
    "别动"——否则改一次端口就把密码弄丢，而且一点提示都没有。

    这里走的是**真的加解密**：改完之后真发一次信，断言 adapter 收到的还是
    原来那个密码。只断言 `has_secret` 的话，密文被换成别的东西也看不出来。
    """
    row = _add(db, password="first-secret")
    _update(db, row.id, port=2525)
    server = _FakeServer()
    send_mail(
        db,
        account_id=ACCOUNT,
        to_addrs=["you@example.org"],
        subject="s",
        body="b",
        transport=_transport(server),
    )
    assert _row(db, row.id).config["port"] == 2525
    assert server.logged_in_as == ("me@example.org", "first-secret")


def test_updating_does_not_silently_disable_or_change_the_active_one(db):
    """★ `enabled` / `is_default` 不在部分更新里改——它们各有自己的按钮。

    混进去的话，用户只改了个端口就会悄悄把它停用掉、或者从生效上摘下来
    （§42.3② 踩过的同款，§49 又在四个按钮上栽了一次）。
    """
    first = _add(db, host="a.example.org")
    second = _add(db, host="b.example.org")
    set_active_mail_profile(db, account_id=ACCOUNT, profile_id=second.id)

    _update(db, second.id, name="改个名", host="b.example.org")

    assert _row(db, second.id).enabled is True
    assert active_mail_profile(db, ACCOUNT).id == second.id
    assert _row(db, first.id).is_default is False


def test_a_partial_update_is_a_loud_error_not_a_silent_wipe(db):
    """★★ 那五个 config 字段必填，所以漏传是 `TypeError`，不是"把它清空"。

    这条是我自己的测试逼出来的：第一版给 `username`/`from_addr` 留了 `""`
    默认值，于是"只改端口"把用户名和发件人一起清掉了，而报出来的错误是
    adapter 那层的「邮件地址不能为空」——和真因完全不沾边。
    和 §49 把启停的 `enabled` 改成必填是同一条：**"漏传"和"要清空"必须长得
    不一样。**
    """
    row = _add(db)
    with pytest.raises(TypeError):
        update_mail_profile(db, account_id=ACCOUNT, profile_id=row.id, host="smtp.example.org")
    assert _row(db, row.id).config["username"] == "me@example.org"


# ── ★ 挑哪一条（这一轮唯一的新语义）─────────────────────────────────────


def test_disabling_the_active_one_falls_back_to_another_enabled_one(db):
    """★★ 这就是「启用」和「生效」必须是**两种标记**的理由（§39.G1）：
    停用 ★ 那一条之后，发信会退到别的启用着的那条，而不是直接发不出去。"""
    first = _add(db, host="a.example.org")
    second = _add(db, host="b.example.org")
    set_mail_profile_enabled(db, account_id=ACCOUNT, profile_id=first.id, enabled=False)
    assert active_mail_profile(db, ACCOUNT).id == second.id


# ── 发信 ─────────────────────────────────────────────────────────────────


def test_sending_without_any_profile_says_to_add_one(db):
    """★ 两种「没法发信」报**不同的话**（§37.6 的同一条）：一条都没配 →
    去加一条。"""
    with pytest.raises(MailNotConfigured) as excinfo:
        send_mail(db, account_id=ACCOUNT, to_addrs=["you@example.org"], subject="s", body="b")
    assert str(excinfo.value) == NO_MAIL_PROFILE_ERROR


def test_sending_uses_the_active_profile_not_just_the_first(db):
    """★★ 这一轮的全部意义：发信走的是**生效的那条**，不是第一条。"""
    _add(db, host="first.example.org", username="first@example.org", password="pw-first")
    second = _add(db, host="second.example.org", username="second@example.org", password="pw-second")
    set_active_mail_profile(db, account_id=ACCOUNT, profile_id=second.id)

    server = _FakeServer()
    send_mail(
        db,
        account_id=ACCOUNT,
        to_addrs=["you@example.org"],
        subject="s",
        body="b",
        transport=_transport(server),
    )
    assert server.opened[0] == "second.example.org"
    assert server.logged_in_as == ("second@example.org", "pw-second")


def test_a_rejected_send_propagates_as_smtp_error(db):
    _add(db)
    with pytest.raises(SmtpError):
        send_mail(
            db,
            account_id=ACCOUNT,
            to_addrs=["you@example.org"],
            subject="s",
            body="b",
            transport=_transport(_FakeServer(fail_on="send")),
        )


# ── 「测一下」（★ 按行给）────────────────────────────────────────────────


def test_check_uses_that_rows_own_password(db):
    """★ 按行测就得用那一行自己的凭据。拿生效那条的密码去测别的行，等于测了
    一个不存在的组合——而且会得出一个误导性的结论。"""
    _add(db, host="a.example.org", username="a@example.org", password="pw-a")
    second = _add(db, host="b.example.org", username="b@example.org", password="pw-b")
    server = _FakeServer()
    check_mail_profile(
        db, account_id=ACCOUNT, profile_id=second.id, transport=_transport(server)
    )
    assert server.opened[0] == "b.example.org"
    assert server.logged_in_as == ("b@example.org", "pw-b")


def test_a_failed_check_is_recorded_rather_than_raised(db):
    """失败不抛——设置页要把"上次测试没通"显示出来，抛异常的话那一行就没了。"""
    row = _add(db)
    result = check_mail_profile(
        db,
        account_id=ACCOUNT,
        profile_id=row.id,
        transport=_transport(_FakeServer(fail_on="login")),
    )
    assert not result.ok
    assert _row(db, row.id).last_check_ok is False
    assert _row(db, row.id).last_check_message
