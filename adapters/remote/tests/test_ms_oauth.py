
import httpx
import pytest

from adapters.remote import ms_oauth
from caps.remotestore import RemoteAuthError, RemoteStoreError, RemoteUnavailable


def server(*replies):
    seen = []
    queue = list(replies)

    def handle(request):
        seen.append((str(request.url), dict(x.split("=", 1) for x in request.content.decode().split("&"))))
        status, body = queue.pop(0)
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handle), seen


FLOW = {"device_code": "dc", "user_code": "ABCD-1234", "verification_uri": "https://microsoft.com/devicelogin",
        "expires_in": 900, "interval": 5}


def test_start_device_flow_asks_for_files_scope_and_offline_access():
    transport, seen = server((200, FLOW))
    flow = ms_oauth.start_device_flow("app-id", transport=transport)
    assert (flow.user_code, flow.interval) == ("ABCD-1234", 5)
    url, form = seen[0]
    assert url.endswith("/common/oauth2/v2.0/devicecode")
    assert form["client_id"] == "app-id" and "Files.ReadWrite" in form["scope"] and "offline_access" in form["scope"]


def test_poll_pending_then_tokens():
    flow = ms_oauth.DeviceFlow("dc", "U", "https://x", 9e12, 5)
    transport, _ = server((400, {"error": "authorization_pending"}), (400, {"error": "slow_down"}),
                          (200, {"access_token": "a", "refresh_token": "r", "expires_in": 3600}))
    assert ms_oauth.poll_device_flow("id", flow, transport=transport) == ms_oauth.Pending()
    assert ms_oauth.poll_device_flow("id", flow, transport=transport) == ms_oauth.Pending(slow_down=True)
    tokens = ms_oauth.poll_device_flow("id", flow, transport=transport)
    assert (tokens.access_token, tokens.refresh_token) == ("a", "r")


@pytest.mark.parametrize("code,message", [
    ("authorization_declined", "拒绝"), ("expired_token", "过期"), ("invalid_client", "应用 ID")])
def test_poll_failures_are_explained(code, message):
    flow = ms_oauth.DeviceFlow("dc", "U", "https://x", 9e12, 5)
    transport, _ = server((400, {"error": code}))
    with pytest.raises(RemoteStoreError, match=message):
        ms_oauth.poll_device_flow("id", flow, transport=transport)


def test_expired_code_is_rejected_without_asking_microsoft():
    flow = ms_oauth.DeviceFlow("dc", "U", "https://x", 0, 5)
    with pytest.raises(RemoteAuthError, match="过期"):
        ms_oauth.poll_device_flow("id", flow, transport=httpx.MockTransport(lambda r: pytest.fail("不该联网")))


def test_refresh_returns_the_rotated_refresh_token():
    transport, seen = server((200, {"access_token": "a2", "refresh_token": "r2", "expires_in": 3600}))
    tokens = ms_oauth.refresh_tokens("id", "r1", transport=transport)
    assert (tokens.access_token, tokens.refresh_token) == ("a2", "r2")
    assert seen[0][1]["refresh_token"] == "r1" and seen[0][1]["grant_type"] == "refresh_token"


def test_revoked_grant_says_reconnect_and_hides_the_token():
    transport, _ = server((400, {"error": "invalid_grant", "error_description": "AADSTS70008"}))
    with pytest.raises(RemoteAuthError) as raised:
        ms_oauth.refresh_tokens("id", "secret-refresh", transport=transport)
    assert "重新连接" in str(raised.value) and "secret-refresh" not in str(raised.value)


def test_outage_is_unavailable():
    transport, _ = server((503, {}))
    with pytest.raises(RemoteUnavailable):
        ms_oauth.refresh_tokens("id", "r", transport=transport)


def test_single_tenant_app_gets_a_specific_fix_not_a_vague_error():
    transport, _ = server((400, {"error": "invalid_request", "error_description": "AADSTS50059: No tenant-identifying information"}))
    with pytest.raises(RemoteStoreError, match="受支持的账户类型"):
        ms_oauth.start_device_flow("id", transport=transport)


def test_pkce_challenge_is_the_sha256_of_the_verifier():
    import base64
    import hashlib
    verifier, challenge = ms_oauth.new_pkce()
    assert challenge == base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert ms_oauth.new_pkce()[0] != verifier                     # 每次都不一样


def test_authorize_url_carries_state_pkce_and_the_files_scope():
    from urllib.parse import parse_qs, urlsplit
    url = ms_oauth.authorize_url("app-id", "https://site.example/cb", "st", "chal")
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert parts.path.endswith("/common/oauth2/v2.0/authorize")
    assert (query["client_id"], query["redirect_uri"], query["state"]) == ("app-id", "https://site.example/cb", "st")
    assert query["code_challenge"] == "chal" and query["code_challenge_method"] == "S256"
    assert "Files.ReadWrite" in query["scope"] and "offline_access" in query["scope"] and query["response_type"] == "code"


def test_exchange_code_sends_the_verifier_and_returns_tokens():
    transport, seen = server((200, {"access_token": "a", "refresh_token": "r", "expires_in": 3600}))
    tokens = ms_oauth.exchange_code("id", "the-code", "https://site.example/cb", "ver", transport=transport)
    assert (tokens.access_token, tokens.refresh_token) == ("a", "r")
    form = seen[0][1]
    assert form["grant_type"] == "authorization_code" and form["code_verifier"] == "ver" and form["code"] == "the-code"


def test_exchange_code_explains_failures():
    cases = [
        ((400, {"error": "invalid_request", "error_description": "AADSTS50011: reply url"}), RemoteStoreError, "没有登记这个回调地址"),
        ((400, {"error": "invalid_grant"}), RemoteAuthError, "已失效"),
        ((503, {}), RemoteUnavailable, "暂时不可用"),
    ]
    for reply, exc, text in cases:
        transport, _ = server(reply)
        with pytest.raises(exc, match=text):
            ms_oauth.exchange_code("id", "c", "https://site.example/cb", "v", transport=transport)
