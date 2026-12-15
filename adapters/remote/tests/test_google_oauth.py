import httpx
import pytest

from adapters.remote import google_oauth
from caps.remotestore import RemoteAuthError, RemoteStoreError, RemoteUnavailable


def server(*replies):
    seen = []
    queue = list(replies)

    def handle(request):
        seen.append((str(request.url), dict(x.split("=", 1) for x in request.content.decode().split("&"))))
        status, body = queue.pop(0)
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handle), seen


def test_authorize_url_asks_for_offline_drive_file_access_with_pkce():
    from urllib.parse import parse_qs, urlsplit
    url = google_oauth.authorize_url("cid", "https://site.example/cb", "st", "chal")
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert parts.netloc == "accounts.google.com"
    assert query["scope"] == "https://www.googleapis.com/auth/drive.file"      # 只要应用自己的文件
    assert query["access_type"] == "offline" and "consent" in query["prompt"]   # 每次都给刷新令牌
    assert (query["code_challenge"], query["code_challenge_method"], query["state"]) == ("chal", "S256", "st")


def test_exchange_sends_secret_and_verifier_and_needs_a_refresh_token():
    transport, seen = server((200, {"access_token": "a", "refresh_token": "r", "expires_in": 3599}))
    tokens = google_oauth.exchange_code("cid", "sec", "code", "https://site.example/cb", "ver", transport=transport)
    assert (tokens.access_token, tokens.refresh_token) == ("a", "r")
    form = seen[0][1]
    assert form["client_secret"] == "sec" and form["code_verifier"] == "ver" and form["grant_type"] == "authorization_code"
    transport, _ = server((200, {"access_token": "a", "expires_in": 3599}))
    with pytest.raises(RemoteStoreError, match="长期授权"):
        google_oauth.exchange_code("cid", "sec", "code", "https://site.example/cb", "ver", transport=transport)


def test_refresh_keeps_the_old_refresh_token_because_google_does_not_rotate():
    transport, seen = server((200, {"access_token": "a2", "expires_in": 3599}))
    tokens = google_oauth.refresh_tokens("cid", "sec", "old-refresh", transport=transport)
    assert (tokens.access_token, tokens.refresh_token) == ("a2", "old-refresh")
    assert seen[0][1]["grant_type"] == "refresh_token" and seen[0][1]["client_secret"] == "sec"


def test_failures_are_explained_without_leaking_secrets():
    cases = [
        ((400, {"error": "invalid_grant"}), True, RemoteAuthError, "7 天"),
        ((400, {"error": "invalid_grant"}), False, RemoteAuthError, "已失效"),
        ((400, {"error": "redirect_uri_mismatch"}), False, RemoteStoreError, "没有登记这个回调地址"),
        ((401, {"error": "invalid_client"}), False, RemoteStoreError, "Web 应用"),
        ((503, {}), True, RemoteUnavailable, "暂时不可用"),
    ]
    for reply, refreshing, exc, text in cases:
        transport, _ = server(reply)
        with pytest.raises(exc, match=text) as info:
            if refreshing:
                google_oauth.refresh_tokens("cid", "SECRET-VALUE", "r", transport=transport)
            else:
                google_oauth.exchange_code("cid", "SECRET-VALUE", "c", "https://s/cb", "v", transport=transport)
        assert "SECRET-VALUE" not in str(info.value)
