import io
from datetime import datetime

import httpx
import pytest

from adapters.remote import gdrive
from adapters.remote.gdrive import GoogleDriveStore
from adapters.remote.tests.contract_cases import RemoteStoreContract
from adapters.remote.tests.fake_gdrive import FakeDrive
from caps.remotestore import RemoteAuthError, RemoteExists, RemoteNotFound, RemoteStoreError, RemoteUnavailable


def make(server: FakeDrive, *, root: str = "ScholarMind/files", tokens=None, sleeps=None):
    provider = tokens or (lambda force: server.token)
    return GoogleDriveStore(provider, root=root, transport=server.transport(),
                            sleep=(sleeps.append if sleeps is not None else lambda s: None))


def quota_error(reason: str, status: int = 403, headers=None) -> httpx.Response:
    return httpx.Response(status, headers=headers, json={"error": {
        "code": status, "message": "x", "errors": [{"reason": reason}]}})


class TestGoogleDriveStore(RemoteStoreContract):
    @pytest.fixture()
    def store(self):
        return make(FakeDrive())


def test_check_creates_the_root_folder_chain_under_my_drive():
    server = FakeDrive()
    store = make(server, root="a/b")
    store.check()
    store.check()                                          # 再来一次不会重复建
    assert server.dirs() == {"a", "a/b"}


def test_empty_root_means_my_drive_itself():
    server = FakeDrive()
    store = make(server, root="")
    store.put("x.bin", io.BytesIO(b"1"))
    assert server.files() == {"x.bin": b"1"}


def test_small_file_is_one_multipart_upload_and_parents_are_created():
    server = FakeDrive()
    result = make(server).put("x/y/z.bin", io.BytesIO(b"hi"))
    assert server.files() == {"ScholarMind/files/x/y/z.bin": b"hi"}
    assert result.size == 2 and isinstance(result.modified, datetime) and result.modified.tzinfo is None
    assert [u for m, u, _a in server.requests if m == "POST" and "/upload/" in u] == [gdrive.UPLOAD]


def test_overwrite_keeps_the_file_id():
    server = FakeDrive()
    store = make(server)
    store.put("a.bin", io.BytesIO(b"one"))
    before = {i for i in server.data}
    store.put("a.bin", io.BytesIO(b"two!"))
    assert {i for i in server.data} == before
    assert server.files() == {"ScholarMind/files/a.bin": b"two!"}


def test_large_file_uses_a_resumable_session_in_aligned_pieces(monkeypatch):
    monkeypatch.setattr(gdrive, "SIMPLE_UPLOAD_LIMIT", 100)
    monkeypatch.setattr(gdrive, "UPLOAD_PIECE", 2 * 262_144)
    server = FakeDrive()
    data = bytes(range(256)) * 5000                        # 1.28 MB → 3 片
    result = make(server).put("big/x.bin", io.BytesIO(data))
    assert result.size == len(data)
    assert server.files()["ScholarMind/files/big/x.bin"] == data
    pieces = [r for r in server.requests if r[0] == "PUT" and "up.fake" in r[1]]
    assert len(pieces) == 3 and not any(authorized for _m, _u, authorized in pieces)


def test_large_overwrite_keeps_the_id(monkeypatch):
    monkeypatch.setattr(gdrive, "SIMPLE_UPLOAD_LIMIT", 100)
    monkeypatch.setattr(gdrive, "UPLOAD_PIECE", 262_144)
    server = FakeDrive()
    store = make(server)
    store.put("f.bin", io.BytesIO(b"small"))
    before = set(server.data)
    store.put("f.bin", io.BytesIO(b"q" * 600_000))
    assert set(server.data) == before and len(server.files()["ScholarMind/files/f.bin"]) == 600_000


def test_failed_resumable_session_is_abandoned(monkeypatch):
    monkeypatch.setattr(gdrive, "SIMPLE_UPLOAD_LIMIT", 100)
    monkeypatch.setattr(gdrive, "UPLOAD_PIECE", 262_144)
    server = FakeDrive()
    store = make(server)
    real, state = server.handle, {"n": 0}

    def handle(request):
        if "up.fake" in str(request.url) and request.method == "PUT":
            state["n"] += 1
            if state["n"] >= 2:
                return quota_error("storageQuotaExceeded")
        return real(request)

    store._client = httpx.Client(transport=httpx.MockTransport(handle))
    with pytest.raises(RemoteStoreError, match="空间不足"):
        store.put("f.bin", io.BytesIO(b"q" * 700_000))
    assert server.sessions == {} and not server.data


def test_duplicate_names_resolve_to_the_earliest_created():
    server = FakeDrive()
    store = make(server)
    store.put("d/x.bin", io.BytesIO(b"first"))
    folder = next(i for i, n in server.nodes.items() if n["name"] == "d")
    server.add("x.bin", folder, b"second-longer")
    server.add("d", server.nodes[folder]["parents"][0])    # 同名文件夹也有一个重复的
    assert b"".join(store.get("d/x.bin")) == b"first"
    assert store.stat("d/x.bin").size == 5
    assert [(o.path, o.size) for o in store.list()] == [("d/x.bin", 5)]
    store.put("d/x.bin", io.BytesIO(b"1st"))               # 更新的也是最早那个
    assert b"".join(store.get("d/x.bin")) == b"1st"


def test_quotes_and_backslashes_are_escaped_in_queries():
    server = FakeDrive()
    store = make(server, root="")
    tricky = "it's a \\ test.bin"
    server.add(tricky, "root", b"found")
    assert store._find("root", tricky)["name"] == tricky
    assert server.queries[-1] == "'root' in parents and name='it\\'s a \\\\ test.bin' and trashed=false"
    store.put("o'neil's.bin", io.BytesIO(b"quoted"))
    assert b"".join(store.get("o'neil's.bin")) == b"quoted"


def test_folder_cache_survives_deletion_behind_our_back():
    server = FakeDrive()
    store = make(server)
    store.put("a/b.bin", io.BytesIO(b"1"))                 # 缓存了 ScholarMind/files/a 等
    server.remove(next(i for i, n in server.nodes.items() if n["name"] == "ScholarMind"))
    store.put("a/c.bin", io.BytesIO(b"2"))                 # 缓存里的 id 已经不存在 → 清缓存重建
    assert server.files() == {"ScholarMind/files/a/c.bin": b"2"}
    assert store.stat("a/b.bin") is None
    assert b"".join(store.get("a/c.bin")) == b"2"


def test_stat_returns_size_as_int_and_ignores_folders():
    server = FakeDrive()
    store = make(server)
    store.put("a/b.bin", io.BytesIO(b"12345"))
    assert store.stat("a/b.bin").size == 5
    assert store.stat("a") is None and store.stat("zzz.bin") is None


def test_list_follows_paging():
    server = FakeDrive(page_size=2)
    store = make(server)
    for i in range(7):
        store.put(f"d/f{i}.bin", io.BytesIO(b"x"))
    assert [o.path for o in store.list("d")] == [f"d/f{i}.bin" for i in range(7)]


def test_move_to_an_existing_target_raises_exists_and_changes_nothing():
    server = FakeDrive()
    store = make(server)
    store.put("a.bin", io.BytesIO(b"1"))
    store.put("dir/b.bin", io.BytesIO(b"2"))
    with pytest.raises(RemoteExists):
        store.move("a.bin", "dir/b.bin")
    assert server.files() == {"ScholarMind/files/a.bin": b"1", "ScholarMind/files/dir/b.bin": b"2"}


def test_move_keeps_the_file_id_and_is_a_single_patch():
    server = FakeDrive()
    store = make(server)
    store.put("a.bin", io.BytesIO(b"1"))
    before = set(server.data)
    server.requests.clear()
    store.move("a.bin", "new/deeper/b.bin")
    assert set(server.data) == before and server.files() == {"ScholarMind/files/new/deeper/b.bin": b"1"}
    assert [m for m, _u, _a in server.requests].count("PATCH") == 1


def test_rename_in_the_same_folder():
    server = FakeDrive()
    store = make(server)
    store.put("d/a.bin", io.BytesIO(b"1"))
    store.move("d/a.bin", "d/b.bin")
    assert server.files() == {"ScholarMind/files/d/b.bin": b"1"}


def test_expired_token_is_refreshed_once_and_retried():
    server = FakeDrive(token="fresh")
    calls = []

    def provider(force):
        calls.append(force)
        return "fresh" if force else "stale"

    store = make(server, tokens=provider)
    store.put("a.bin", io.BytesIO(b"x"))
    assert calls[:2] == [False, True]
    assert server.files() == {"ScholarMind/files/a.bin": b"x"}


def test_expired_token_during_download_is_refreshed():
    server = FakeDrive(token="fresh")
    store = make(server)
    store.put("a.bin", io.BytesIO(b"data"))
    seen = []

    def provider(force):
        seen.append(force)
        return "fresh" if force or len(seen) > 1 else "stale"

    store2 = make(server, tokens=provider)
    assert b"".join(store2.get("a.bin")) == b"data"
    assert True in seen


def test_token_that_stays_invalid_is_an_auth_error_without_leaking_it():
    store = make(FakeDrive(token="right"), tokens=lambda force: "wrong-secret-token")
    with pytest.raises(RemoteAuthError, match="重新连接") as raised:
        store.check()
    assert "wrong-secret-token" not in str(raised.value)


def test_throttling_waits_retry_after_then_succeeds():
    server = FakeDrive()
    server.fail_next = [httpx.Response(429, headers={"Retry-After": "7"})]
    sleeps: list[float] = []
    make(server, sleeps=sleeps).check()
    assert sleeps == [7.0]


@pytest.mark.parametrize("reason", ["rateLimitExceeded", "userRateLimitExceeded", "sharingRateLimitExceeded"])
def test_rate_limit_403_is_retried_not_a_permission_error(reason):
    server = FakeDrive()
    server.fail_next = [quota_error(reason)]
    sleeps: list[float] = []
    make(server, sleeps=sleeps).check()
    assert len(sleeps) == 1


def test_persistent_rate_limit_403_gives_up_as_unavailable():
    server = FakeDrive()
    server.fail_next = [quota_error("userRateLimitExceeded")] * 10
    with pytest.raises(RemoteUnavailable):
        make(server).check()


def test_storage_quota_exceeded_says_out_of_space():
    server = FakeDrive()
    store = make(server)
    store.check()
    server.fail_next = [quota_error("storageQuotaExceeded")]
    with pytest.raises(RemoteStoreError, match="空间不足") as raised:
        store.put("a.bin", io.BytesIO(b"x"))
    assert not isinstance(raised.value, RemoteAuthError)


def test_other_403_is_a_permission_error():
    server = FakeDrive()
    server.fail_next = [quota_error("forbidden")]
    with pytest.raises(RemoteAuthError, match="没有权限"):
        make(server).check()


def test_persistent_outage_gives_up_as_unavailable():
    server = FakeDrive()
    server.fail_next = [httpx.Response(503)] * 10
    with pytest.raises(RemoteUnavailable):
        make(server).check()


def test_network_failure_is_unavailable_not_a_crash():
    def boom(request):
        raise httpx.ConnectError("refused")

    store = GoogleDriveStore(lambda force: "t", transport=httpx.MockTransport(boom), sleep=lambda s: None)
    with pytest.raises(RemoteUnavailable):
        store.check()


def test_unicode_names_roundtrip():
    store = make(FakeDrive())
    store.put("文献 备份/2026-12 #1 100%.bin", io.BytesIO(b"ok"))
    assert [o.path for o in store.list()] == ["文献 备份/2026-12 #1 100%.bin"]
    assert b"".join(store.get("文献 备份/2026-12 #1 100%.bin")) == b"ok"


def test_get_missing_file_is_not_found():
    with pytest.raises(RemoteNotFound):
        b"".join(make(FakeDrive()).get("nope.bin"))


def test_get_404_on_the_media_request_is_not_found():
    server = FakeDrive()
    store = make(server)
    store.put("a.bin", io.BytesIO(b"x"))
    real = server.handle

    def handle(request):
        if request.url.params.get("alt") == "media":
            return httpx.Response(404, json={"error": {"errors": [{"reason": "notFound"}]}})
        return real(request)

    store._client = httpx.Client(transport=httpx.MockTransport(handle))
    with pytest.raises(RemoteNotFound):
        b"".join(store.get("a.bin"))
