import io

import httpx
import pytest

from adapters.remote import onedrive
from adapters.remote.onedrive import OneDriveStore
from adapters.remote.tests.contract_cases import RemoteStoreContract
from adapters.remote.tests.fake_graph import FakeGraph
from caps.remotestore import InvalidRemotePath, RemoteAuthError, RemoteNotFound, RemoteUnavailable


def make(server: FakeGraph, *, root: str = "scholarmind", tokens=None, sleeps=None):
    provider = tokens or (lambda force: server.token)
    return OneDriveStore(provider, root=root, transport=server.transport(),
                         sleep=(sleeps.append if sleeps is not None else lambda s: None))


class TestOneDriveStore(RemoteStoreContract):
    @pytest.fixture()
    def store(self):
        return make(FakeGraph())


def test_check_creates_the_root_folder_chain():
    server = FakeGraph()
    make(server, root="a/b").check()
    assert {"a", "a/b"} <= server.dirs


def test_small_file_is_one_put_and_parents_are_created():
    server = FakeGraph()
    make(server).put("x/y/z.bin", io.BytesIO(b"hi"))
    assert server.files == {"scholarmind/x/y/z.bin": b"hi"}
    assert [m for m, u, _a in server.requests if m == "PUT"] == ["PUT"]


def test_large_file_uses_an_upload_session_in_aligned_pieces(monkeypatch):
    monkeypatch.setattr(onedrive, "SIMPLE_UPLOAD_LIMIT", 100)
    monkeypatch.setattr(onedrive, "UPLOAD_PIECE", 2 * 327_680)
    server = FakeGraph()
    data = bytes(range(256)) * 5000                       # 1.28 MB → 3 片
    result = make(server).put("big/x.bin", io.BytesIO(data))
    assert result.size == len(data)
    assert server.files["scholarmind/big/x.bin"] == data
    pieces = [r for r in server.requests if r[0] == "PUT" and "up.fake" in r[1]]
    assert len(pieces) == 2 and not any(authorized for _m, _u, authorized in pieces)


def test_failed_upload_session_is_cancelled(monkeypatch):
    monkeypatch.setattr(onedrive, "SIMPLE_UPLOAD_LIMIT", 100)
    monkeypatch.setattr(onedrive, "UPLOAD_PIECE", 327_680)
    server = FakeGraph()
    store = make(server)
    # 第一片成功，第二片起服务器一直 507
    real = server.handle
    state = {"n": 0}

    def handle(request):
        if "up.fake" in str(request.url) and request.method == "PUT":
            state["n"] += 1
            if state["n"] >= 2:
                return httpx.Response(507, json={"error": {"code": "quotaLimitReached"}})
        return real(request)

    store._client = httpx.Client(transport=httpx.MockTransport(handle))
    with pytest.raises(Exception, match="空间不足"):
        store.put("f.bin", io.BytesIO(b"q" * 700_000))
    assert server.sessions == {} and "scholarmind/f.bin" not in server.files


def test_download_follows_redirect_without_leaking_the_token():
    server = FakeGraph()
    store = make(server)
    store.put("a.bin", io.BytesIO(b"payload"))
    assert b"".join(store.get("a.bin")) == b"payload"
    downloads = [r for r in server.requests if "dl.fake" in r[1]]
    assert downloads and not any(authorized for _m, _u, authorized in downloads)


def test_list_follows_paging():
    server = FakeGraph(page_size=2)
    store = make(server)
    for i in range(7):
        store.put(f"d/f{i}.bin", io.BytesIO(b"x"))
    assert [o.path for o in store.list("d")] == [f"d/f{i}.bin" for i in range(7)]


def test_expired_token_is_refreshed_once_and_retried():
    server = FakeGraph(token="fresh")
    calls = []

    def provider(force):
        calls.append(force)
        return "fresh" if force else "stale"

    store = make(server, tokens=provider)
    store.put("a.bin", io.BytesIO(b"x"))
    assert calls[:2] == [False, True]
    assert server.files == {"scholarmind/a.bin": b"x"}


def test_token_that_stays_invalid_is_an_auth_error_without_leaking_it():
    store = make(FakeGraph(token="right"), tokens=lambda force: "wrong-secret-token")
    with pytest.raises(RemoteAuthError) as raised:
        store.check()
    assert "wrong-secret-token" not in str(raised.value)


def test_throttling_waits_retry_after_then_succeeds():
    server = FakeGraph()
    server.fail_next = [httpx.Response(429, headers={"Retry-After": "7"})]
    sleeps: list[float] = []
    store = make(server, sleeps=sleeps)
    store.check()
    assert sleeps == [7.0]


def test_persistent_outage_gives_up_as_unavailable():
    server = FakeGraph()
    server.fail_next = [httpx.Response(503)] * 10
    with pytest.raises(RemoteUnavailable):
        make(server).check()


def test_network_failure_is_unavailable_not_a_crash():
    def boom(request):
        raise httpx.ConnectError("refused")

    store = OneDriveStore(lambda force: "t", transport=httpx.MockTransport(boom), sleep=lambda s: None)
    with pytest.raises(RemoteUnavailable):
        store.check()


@pytest.mark.parametrize("name", ['a:b.pdf', 'what?.pdf', 'x/trailing.', 'x/ lead.pdf', 'a"b.pdf', 'a|b'])
def test_names_onedrive_would_refuse_are_rejected_up_front(name):
    server = FakeGraph()
    with pytest.raises(InvalidRemotePath):
        make(server).put(name, io.BytesIO(b"x"))
    assert not server.files


def test_unicode_and_hash_in_names_roundtrip():
    store = make(FakeGraph())
    store.put("文献 备份/2026-12 #1 100%.bin", io.BytesIO(b"ok"))
    assert [o.path for o in store.list()] == ["文献 备份/2026-12 #1 100%.bin"]
    assert b"".join(store.get("文献 备份/2026-12 #1 100%.bin")) == b"ok"


def test_get_missing_file_is_not_found():
    with pytest.raises(RemoteNotFound):
        b"".join(make(FakeGraph()).get("nope.bin"))
