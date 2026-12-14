"""Outlook（OAuth + Graph）这一路。联网都走 `httpx.MockTransport`；令牌存取走真的加解密。"""

import json
from urllib.parse import unquote

import httpx
import pytest

from adapters.delivery.smtp import SmtpError
from domain.connections import get_connection
from features.mail_delivery import (
    MailNotConfigured,
    add_mail_profile,
    add_outlook_profile,
    check_mail_profile,
    is_outlook,
    outlook_pending,
    outlook_poll,
    outlook_start,
    send_mail,
)
from features.mail_delivery import service as mail_service
from infra.config import settings

ACCOUNT = 1


@pytest.fixture(autouse=True)
def _client_id(monkeypatch):
    cfg = settings()
    monkeypatch.setattr(type(cfg), "onedrive_client_id", "app-id", raising=False)
    monkeypatch.setattr(cfg, "onedrive_client_id", "app-id", raising=False)


class _Microsoft:
    """假微软：设备码、令牌、Graph。记下收到的请求。"""

    def __init__(self, *, pending_polls=0, refresh_returns="rt-2", send_status=202):
        self.pending_polls = pending_polls
        self.refresh_returns = refresh_returns
        self.send_status = send_status
        self.sent = []
        self.token_requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/devicecode"):
            return httpx.Response(200, json={"device_code": "dc", "user_code": "ABCD", "expires_in": 900,
                                             "interval": 5, "verification_uri": "https://microsoft.com/devicelogin"})
        if url.endswith("/token"):
            form = {k: unquote(v.replace("+", " ")) for k, v in (x.split("=", 1) for x in request.content.decode().split("&"))}
            self.token_requests.append(form)
            if form["grant_type"].startswith("urn:"):
                if self.pending_polls > 0:
                    self.pending_polls -= 1
                    return httpx.Response(400, json={"error": "authorization_pending"})
                return httpx.Response(200, json={"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600})
            return httpx.Response(200, json={"access_token": "at-2", "refresh_token": self.refresh_returns,
                                             "expires_in": 3600})
        if "/me/sendMail" in url:
            self.sent.append((request.headers["authorization"], json.loads(request.content)))
            return httpx.Response(self.send_status, json={"error": {"code": "ErrorAccessDenied"}} if self.send_status == 403 else {})
        if "/me" in url:
            return httpx.Response(200, json={"mail": "me@example.org"})
        return httpx.Response(500)


def _connected(db, ms):
    profile = add_outlook_profile(db, account_id=ACCOUNT)
    outlook_start(db, account_id=ACCOUNT, profile_id=profile.id, transport=httpx.MockTransport(ms))
    assert outlook_poll(db, account_id=ACCOUNT, profile_id=profile.id, transport=httpx.MockTransport(ms)) == "connected"
    return profile


def test_device_flow_connects_and_reads_the_mailbox(db):
    ms = _Microsoft(pending_polls=1)
    profile = add_outlook_profile(db, account_id=ACCOUNT)
    assert is_outlook(profile) and profile.config["connected"] is False and profile.is_default
    started = outlook_start(db, account_id=ACCOUNT, profile_id=profile.id, transport=httpx.MockTransport(ms))
    assert started["user_code"] == "ABCD"
    assert outlook_pending(db, account_id=ACCOUNT, profile_id=profile.id)["user_code"] == "ABCD"
    transport = httpx.MockTransport(ms)
    assert outlook_poll(db, account_id=ACCOUNT, profile_id=profile.id, transport=transport) == "pending"
    assert outlook_poll(db, account_id=ACCOUNT, profile_id=profile.id, transport=transport) == "connected"
    after = get_connection(db, profile.id)
    assert after.config["connected"] is True and after.config["from_addr"] == "me@example.org"
    assert outlook_pending(db, account_id=ACCOUNT, profile_id=profile.id) is None


def test_send_uses_graph_and_stores_the_rotated_refresh_token(db):
    ms = _Microsoft()
    profile = _connected(db, ms)
    send_mail(db, account_id=ACCOUNT, to_addrs=["a@example.org"], subject="主题", body="正文",
              transport=httpx.MockTransport(ms))
    auth, payload = ms.sent[0]
    assert auth == "Bearer at-2"
    assert payload["message"]["toRecipients"] == [{"emailAddress": {"address": "a@example.org"}}]
    assert payload["message"]["body"] == {"contentType": "Text", "content": "正文"}
    # 微软换发了新刷新令牌（rt-2）→ 必须存回去，下次用新的
    ms2 = _Microsoft()
    send_mail(db, account_id=ACCOUNT, to_addrs=["a@example.org"], subject="s", body="b",
              transport=httpx.MockTransport(ms2))
    assert ms2.token_requests[-1]["refresh_token"] == "rt-2"
    assert profile.id == get_connection(db, profile.id).id


def test_send_before_connecting_says_so(db):
    add_outlook_profile(db, account_id=ACCOUNT)
    with pytest.raises(MailNotConfigured, match="还没有连接 Outlook"):
        send_mail(db, account_id=ACCOUNT, to_addrs=["a@example.org"], subject="s", body="b",
                  transport=httpx.MockTransport(_Microsoft()))


def test_missing_mail_send_permission_explains_what_to_do(db):
    ms = _Microsoft(send_status=403)
    _connected(db, ms)
    with pytest.raises(SmtpError, match="Mail.Send"):
        send_mail(db, account_id=ACCOUNT, to_addrs=["a@example.org"], subject="s", body="b",
                  transport=httpx.MockTransport(ms))


def test_check_does_not_send_and_records_the_result(db):
    ms = _Microsoft()
    profile = _connected(db, ms)
    result = check_mail_profile(db, account_id=ACCOUNT, profile_id=profile.id, transport=httpx.MockTransport(ms))
    assert result.ok and "me@example.org" in result.message
    assert ms.sent == []


def test_a_normal_smtp_profile_is_not_outlook_and_still_has_a_password_path(db):
    smtp = add_mail_profile(db, account_id=ACCOUNT, host="smtp.example.org", username="u", password="pw")
    assert not is_outlook(smtp)
    assert mail_service.mail_config_of(smtp)["provider"] == "smtp"
