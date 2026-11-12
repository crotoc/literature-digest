"""SMTP 适配器的测试。全部用桩，不开真连接。"""

import pytest

from adapters.delivery.smtp import MAX_RECIPIENTS, SmtpError, build_message, check, send

CONFIG = {
    "host": "smtp.example.org",
    "port": 587,
    "username": "me@example.org",
    "from_addr": "me@example.org",
    "security": "starttls",
}


class _FakeServer:
    """记下被调了什么。`with` 用得上，所以要有 __enter__/__exit__。"""

    def __init__(self, fail_on=None):
        self.started_tls = False
        self.logged_in_as = None
        self.sent = []
        self.fail_on = fail_on

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.started_tls = True

    def login(self, username, password):
        if self.fail_on == "login":
            raise AssertionError("不该走到这里")
        self.logged_in_as = (username, password)

    def send_message(self, message):
        self.sent.append(message)


def _transport(server):
    def factory(host, port, security):
        server.opened = (host, port, security)
        return server

    return factory


# ── 拼信 ─────────────────────────────────────────────────────────────────


def test_a_newline_in_an_address_is_refused(self_check=None):
    """★ header injection：邮件头按行分隔，一个带换行的地址能往信里插任意的头。"""
    with pytest.raises(SmtpError):
        build_message(
            from_addr="me@example.org",
            to_addrs=["you@example.org\r\nBcc: victim@example.org"],
            subject="x",
            body="y",
        )


def test_a_newline_in_the_subject_is_flattened_not_refused(self_check=None):
    """主题里粘进换行很常见，压成空格不损失用户的意思。"""
    message = build_message(
        from_addr="me@example.org", to_addrs=["you@example.org"], subject="前\r\n后", body="y"
    )
    assert message["Subject"] == "前 后"


def test_an_empty_subject_gets_a_placeholder():
    message = build_message(from_addr="a@b.c", to_addrs=["d@e.f"], subject="  ", body="y")
    assert message["Subject"] == "(无主题)"


def test_too_many_recipients_is_refused():
    """别让它变成群发工具。"""
    with pytest.raises(SmtpError):
        build_message(
            from_addr="a@b.c",
            to_addrs=[f"x{i}@e.f" for i in range(MAX_RECIPIENTS + 1)],
            subject="x",
            body="y",
        )


@pytest.mark.parametrize("bad", ["", "   ", "nobody", "@example.org", "me@"])
def test_a_malformed_address_is_refused(bad):
    with pytest.raises(SmtpError):
        build_message(from_addr="a@b.c", to_addrs=[bad], subject="x", body="y")


# ── 发信 ─────────────────────────────────────────────────────────────────


def test_send_starts_tls_logs_in_and_sends():
    server = _FakeServer()
    send(CONFIG, password="hunter2", to_addrs=["you@example.org"], subject="标题", body="正文",
         transport=_transport(server))

    assert server.opened == ("smtp.example.org", 587, "starttls")
    assert server.started_tls is True
    assert server.logged_in_as == ("me@example.org", "hunter2")
    assert server.sent[0]["To"] == "you@example.org"
    assert server.sent[0].get_content().strip() == "正文"


def test_ssl_mode_does_not_start_tls_again():
    server = _FakeServer()
    send({**CONFIG, "security": "ssl", "port": 465}, password="x", to_addrs=["you@example.org"],
         subject="t", body="b", transport=_transport(server))

    assert server.opened == ("smtp.example.org", 465, "ssl")
    assert server.started_tls is False


def test_the_port_defaults_per_security_mode():
    for security, port in (("starttls", 587), ("ssl", 465), ("none", 25)):
        server = _FakeServer()
        send({**CONFIG, "security": security, "port": None}, password="x",
             to_addrs=["you@example.org"], subject="t", body="b", transport=_transport(server))
        assert server.opened[1] == port, security


def test_no_username_means_no_login():
    """有些内网中继不要认证，塞一个空用户名登录只会被拒。"""
    server = _FakeServer(fail_on="login")
    send({**CONFIG, "username": ""}, password=None, to_addrs=["you@example.org"],
         subject="t", body="b", transport=_transport(server))

    assert server.logged_in_as is None


def test_a_missing_host_is_a_clear_error():
    with pytest.raises(SmtpError, match="SMTP 主机"):
        send({**CONFIG, "host": ""}, password="x", to_addrs=["a@b.c"], subject="t", body="b",
             transport=_transport(_FakeServer()))


def test_an_unknown_security_mode_is_refused():
    with pytest.raises(SmtpError, match="security"):
        send({**CONFIG, "security": "magic"}, password="x", to_addrs=["a@b.c"], subject="t",
             body="b", transport=_transport(_FakeServer()))


# ── check ────────────────────────────────────────────────────────────────


def test_check_connects_and_logs_in_but_sends_nothing():
    """"测试连接"不该往别人收件箱里扔信。"""
    server = _FakeServer()
    result = check(CONFIG, password="hunter2", transport=_transport(server))

    assert result.ok is True
    assert server.logged_in_as == ("me@example.org", "hunter2")
    assert server.sent == []


def test_check_reports_a_bad_config_instead_of_raising():
    result = check({**CONFIG, "host": ""}, password="x", transport=_transport(_FakeServer()))

    assert result.ok is False
    assert "SMTP 主机" in result.message


# ── 显示名 ───────────────────────────────────────────────────────────────


def test_a_display_name_is_kept_on_the_from_header():
    """设置页那个框叫「发件人」，人很自然会连名字一起写。"""
    message = build_message(
        from_addr="Rui Chen <me@example.org>",
        to_addrs=["you@example.org"],
        subject="x",
        body="y",
    )
    assert message["From"] == "Rui Chen <me@example.org>"


def test_an_unquoted_comma_in_a_display_name_is_refused():
    """邮件头里**未加引号的逗号就是地址分隔符**，所以这一串是有歧义的，
    `parseaddr` 解不出地址 —— 我们跟着拒掉，不去猜用户的意思。

    （我第一版这条测试断言的是"自动加上引号修好它"，失败了才想清楚哪边
    错：标准是对的，测试错了。要带逗号的显示名就自己加引号，下一条。）
    """
    with pytest.raises(SmtpError):
        build_message(
            from_addr="张三, 李四 <me@example.org>",
            to_addrs=["you@example.org"],
            subject="x",
            body="y",
        )


def test_a_quoted_display_name_round_trips_with_its_quotes():
    """`formataddr` 负责把引号补回去——自己拼字符串会把它们丢掉，
    于是一个地址在收信方那里又被拆成两个。"""
    message = build_message(
        from_addr='"张三, 李四" <me@example.org>',
        to_addrs=["you@example.org"],
        subject="x",
        body="y",
    )
    assert message["From"] == '"张三, 李四" <me@example.org>'


def test_a_bare_name_without_an_address_is_still_refused():
    """只填名字不是合法发件人——这正是实测踩到的那个输入。"""
    with pytest.raises(SmtpError):
        build_message(from_addr="Rui Chen", to_addrs=["you@example.org"], subject="x", body="y")


def test_a_newline_hidden_behind_a_display_name_is_still_refused():
    """换行要在 parseaddr **之前**挡掉——顺序反了就是 header injection。"""
    with pytest.raises(SmtpError):
        build_message(
            from_addr="Name <me@example.org>\r\nBcc: victim@example.org",
            to_addrs=["you@example.org"],
            subject="x",
            body="y",
        )


def test_check_refuses_a_sender_that_is_not_an_address():
    """★ 连得上、登得进，但发件人填错了——这个"测一下"必须说不行，
    否则它报的"通了"是骗人的（实测就是这么漏过去的）。"""
    bad = dict(CONFIG, from_addr="Rui Chen")
    result = check(bad, password="pw", transport=_transport(_FakeServer()))
    assert result.ok is False


def test_check_falls_back_to_the_username_when_the_sender_is_blank():
    blank = dict(CONFIG, from_addr="")
    result = check(blank, password="pw", transport=_transport(_FakeServer()))
    assert result.ok is True
