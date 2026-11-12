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
from domain.connections import ConnectionNotFound, list_connections
from features.mail_delivery import (
    NO_ACTIVE_MAIL_PROFILE_ERROR,
    NO_MAIL_PROFILE_ERROR,
    MailNotConfigured,
    active_mail_profile,
    add_mail_profile,
    check_mail_profile,
    delete_mail_profile,
    is_configured,
    list_mail_profiles,
    mail_config_of,
    send_mail,
    set_active_mail_profile,
    set_mail_profile_enabled,
    update_mail_profile,
)
from infra.errors import AppError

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


def test_adding_creates_one_connection_row(db):
    row = _add(db)
    assert row.kind == "smtp"
    assert row.config["host"] == "smtp.example.org"
    assert row.config["port"] == 587
    assert row.has_secret
    assert len(list_connections(db, account_id=ACCOUNT, kind="smtp")) == 1


def test_a_blank_name_falls_back_to_the_host(db):
    assert _add(db, name="").name == "smtp.example.org"
    assert _add(db, name="  公司中继  ", host="relay.lan").name == "公司中继"


def test_a_blank_host_is_refused(db):
    """★ 只有主机是必填的：没有主机这条配置发不出任何信，而"保存成功了但发
    不出去"是最难查的那种故障。"""
    with pytest.raises(AppError):
        _add(db, host="   ")


def test_a_profile_without_a_username_is_fine(db):
    """有些内网中继不要认证。所以用户名可以空——只有主机不能空。"""
    row = _add(db, username="", from_addr="", password=None)
    assert row.config["username"] == ""
    assert not row.has_secret


def test_an_unknown_security_mode_is_refused(db):
    with pytest.raises(AppError):
        _add(db, security="quantum")


def test_a_blank_port_is_stored_as_none_so_the_adapter_picks_the_default(db):
    assert _add(db, port=None).config["port"] is None


def test_a_blank_sender_falls_back_to_the_username(db):
    """几乎所有服务商都要求发件人和登录账号一致（不一致直接拒信），所以
    "没填"的正确含义是"和登录账号一样"，不是"空"。"""
    assert _add(db, from_addr="").config["from_addr"] == "me@example.org"


def test_profiles_are_per_account(db):
    _add(db, account_id=ACCOUNT, host="mine.example.org")
    _add(db, account_id=OTHER_ACCOUNT, host="theirs.example.org")
    assert [r.config["host"] for r in list_mail_profiles(db, ACCOUNT)] == ["mine.example.org"]
    assert [r.config["host"] for r in list_mail_profiles(db, OTHER_ACCOUNT)] == ["theirs.example.org"]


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


def test_an_explicit_empty_password_clears_it(db):
    """空字符串 = 明确要求清掉密码（有些内网中继不要认证）。"""
    row = _add(db, password="to-be-cleared")
    _update(db, row.id, password="")
    assert not _row(db, row.id).has_secret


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


def test_the_first_profile_is_the_active_one(db):
    """★ 第一条自动生效。否则只配一个邮箱的人加完会发现信发不出去，而页面上
    看不出是少做了「设为生效」这一步。"""
    row = _add(db)
    assert row.is_default is True
    assert active_mail_profile(db, ACCOUNT).id == row.id


def test_a_second_profile_does_not_steal_the_active_slot(db):
    first = _add(db, host="a.example.org")
    second = _add(db, host="b.example.org")
    assert second.is_default is False
    assert active_mail_profile(db, ACCOUNT).id == first.id


def test_setting_another_one_active_demotes_the_old_one(db):
    first = _add(db, host="a.example.org")
    second = _add(db, host="b.example.org")
    set_active_mail_profile(db, account_id=ACCOUNT, profile_id=second.id)
    assert active_mail_profile(db, ACCOUNT).id == second.id
    assert _row(db, first.id).is_default is False


def test_the_list_includes_disabled_profiles(db):
    """★ 设置页是唯一能把一条再启用回来的地方，滤掉停用的等于让停用悄悄变成
    不可逆（§48.1 给标签立的同一条）。"""
    row = _add(db)
    set_mail_profile_enabled(db, account_id=ACCOUNT, profile_id=row.id, enabled=False)
    assert [r.id for r in list_mail_profiles(db, ACCOUNT)] == [row.id]
    assert active_mail_profile(db, ACCOUNT) is None


def test_active_falls_back_to_the_first_enabled_when_nothing_is_default(db):
    """★ 这个兜底不是可有可无的：没点过「设为生效」不该让信悄悄发不出去。"""
    first = _add(db, host="a.example.org")
    second = _add(db, host="b.example.org")
    # 把 is_default 从所有行上摘掉（手里没有"取消生效"这个动作，所以借停用+启用
    # 不行——这里直接把那条默认的删掉，剩下那条没有 is_default）
    delete_mail_profile(db, account_id=ACCOUNT, profile_id=first.id)
    assert _row(db, second.id).is_default is False
    assert active_mail_profile(db, ACCOUNT).id == second.id


def test_disabling_the_active_one_falls_back_to_another_enabled_one(db):
    """★★ 这就是「启用」和「生效」必须是**两种标记**的理由（§39.G1）：
    停用 ★ 那一条之后，发信会退到别的启用着的那条，而不是直接发不出去。"""
    first = _add(db, host="a.example.org")
    second = _add(db, host="b.example.org")
    set_mail_profile_enabled(db, account_id=ACCOUNT, profile_id=first.id, enabled=False)
    assert active_mail_profile(db, ACCOUNT).id == second.id


def test_deleting_the_active_one_falls_back_instead_of_leaving_nothing(db):
    first = _add(db, host="a.example.org")
    second = _add(db, host="b.example.org")
    name = delete_mail_profile(db, account_id=ACCOUNT, profile_id=first.id)
    assert name == "a.example.org"
    assert active_mail_profile(db, ACCOUNT).id == second.id


def test_a_profile_without_a_host_is_never_the_active_one(db):
    """没填主机的那条发不出信，所以它不能是「生效的那条」。

    2026-10-23 之前主机不是必填的，所以**老数据里**可能有这种半截配置；
    新存的一律过 `_clean_mail_fields`，进不来。这里直接改库里那一行来造出
    那个状态。
    """
    row = _add(db)
    from domain.connections import update_connection

    update_connection(db, row.id, config={"host": "", "username": "me@example.org"})
    assert active_mail_profile(db, ACCOUNT) is None
    assert is_configured(db, ACCOUNT) is False


def test_mail_config_of_normalises_a_free_dict(db):
    """`config` 是自由 dict，所以兜类型和兜默认值**只在这一处**——页面、编辑
    面板和测试读的都是它。"""
    assert mail_config_of(None)["security"] == "starttls"
    row = _add(db, from_addr="", username="me@example.org")
    assert mail_config_of(row)["from_addr"] == "me@example.org"


# ── 发信 ─────────────────────────────────────────────────────────────────


def test_nothing_saved_is_not_configured(db):
    assert is_configured(db, ACCOUNT) is False


def test_sending_without_any_profile_says_to_add_one(db):
    """★ 两种「没法发信」报**不同的话**（§37.6 的同一条）：一条都没配 →
    去加一条。"""
    with pytest.raises(MailNotConfigured) as excinfo:
        send_mail(db, account_id=ACCOUNT, to_addrs=["you@example.org"], subject="s", body="b")
    assert str(excinfo.value) == NO_MAIL_PROFILE_ERROR


def test_sending_with_every_profile_disabled_says_to_enable_one(db):
    """★★ 另一种：配了但没有生效的 → 去启用一条。

    合成一句的话，这一半的人会被指去做一件他已经做过的事（"去加一条"——
    他加过了）。
    """
    row = _add(db)
    set_mail_profile_enabled(db, account_id=ACCOUNT, profile_id=row.id, enabled=False)
    with pytest.raises(MailNotConfigured) as excinfo:
        send_mail(db, account_id=ACCOUNT, to_addrs=["you@example.org"], subject="s", body="b")
    assert str(excinfo.value) == NO_ACTIVE_MAIL_PROFILE_ERROR
    assert NO_ACTIVE_MAIL_PROFILE_ERROR != NO_MAIL_PROFILE_ERROR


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


def test_sending_passes_the_config_and_the_decrypted_password_to_the_adapter(db):
    _add(db, password="app-password")
    server = _FakeServer()
    send_mail(
        db,
        account_id=ACCOUNT,
        to_addrs=["you@example.org", "them@example.org"],
        subject="主题",
        body="正文",
        transport=_transport(server),
    )
    assert server.opened == ("smtp.example.org", 587, "starttls")
    assert server.logged_in_as == ("me@example.org", "app-password")
    assert len(server.sent) == 1
    assert server.sent[0]["To"] == "you@example.org, them@example.org"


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


def test_check_connects_and_logs_in_but_does_not_send(db):
    """**不发信是刻意的**：一次「测一下」往别人收件箱扔一封信是副作用。"""
    row = _add(db)
    server = _FakeServer()
    result = check_mail_profile(
        db, account_id=ACCOUNT, profile_id=row.id, transport=_transport(server)
    )
    assert result.ok
    assert server.logged_in_as == ("me@example.org", "app-password")
    assert server.sent == []


def test_check_records_the_result_on_that_row_only(db):
    """★ 这个「测一下」是**按行**给的（机构代理那张做不到，它的探针要走扩展
    那条账号级的命令循环）。所以结果只能落在被测的那一行上。"""
    first = _add(db, host="a.example.org")
    second = _add(db, host="b.example.org")
    check_mail_profile(db, account_id=ACCOUNT, profile_id=second.id, transport=_transport(_FakeServer()))

    assert _row(db, second.id).last_check_ok is True
    assert _row(db, second.id).last_checked_at is not None
    assert _row(db, first.id).last_checked_at is None, "测一条不该在别的行上留痕"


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


def test_checking_a_disabled_profile_still_works(db):
    """停用的那条也要能测——不然"停用了→测不了→不知道能不能用→不敢启用"
    就成了个死扣。"""
    row = _add(db)
    set_mail_profile_enabled(db, account_id=ACCOUNT, profile_id=row.id, enabled=False)
    assert check_mail_profile(
        db, account_id=ACCOUNT, profile_id=row.id, transport=_transport(_FakeServer())
    ).ok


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
