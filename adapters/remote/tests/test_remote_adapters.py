"""两个适配器过同一套契约（`RemoteStore` 的行为），再各测自己独有的东西。"""

import io

import pytest

from adapters.remote import LocalDirStore, WebDavStore
from adapters.remote.tests.fake_webdav import FakeWebDav
from caps.remotestore import (
    InvalidRemotePath,
    RemoteAuthError,
    RemoteNotFound,
    RemoteStore,
    RemoteUnavailable,
)
from caps.remotestore.testing import MemoryRemoteStore


@pytest.fixture(params=["memory", "local", "webdav"])
def store(request, tmp_path):
    if request.param == "memory":
        return MemoryRemoteStore()
    if request.param == "local":
        return LocalDirStore(tmp_path / "remote")
    return WebDavStore("http://dav.test/dav", "u", "p", root="scholarmind",
                       transport=FakeWebDav("/dav", ("u", "p")).transport())


def test_implements_the_protocol(store):
    assert isinstance(store, RemoteStore)


def test_put_get_roundtrip_and_overwrite(store):
    store.check()
    result = store.put("a/b/file.bin", io.BytesIO(b"hello"))
    assert (result.path, result.size) == ("a/b/file.bin", 5)
    assert b"".join(store.get("a/b/file.bin")) == b"hello"
    store.put("a/b/file.bin", io.BytesIO(b"hello again"))
    assert b"".join(store.get("a/b/file.bin")) == b"hello again"


def test_put_reads_from_the_current_position(store):
    source = io.BytesIO(b"HEADERbody")
    source.seek(6)
    assert store.put("x.bin", source).size == 4
    assert b"".join(store.get("x.bin")) == b"body"


def test_large_file_is_chunked_on_read(store):
    data = b"z" * (3 * (1 << 20) + 17)
    store.put("big.bin", io.BytesIO(data))
    chunks = list(store.get("big.bin"))
    assert b"".join(chunks) == data and len(chunks) >= 3


def test_stat_missing_and_present(store):
    assert store.stat("nope.bin") is None
    store.put("d/e.bin", io.BytesIO(b"123"))
    info = store.stat("d/e.bin")
    assert info is not None and info.size == 3
    assert store.stat("d") is None          # 目录不是文件


def test_get_missing_raises(store):
    with pytest.raises(RemoteNotFound):
        list(store.get("missing.bin"))


def test_list_is_recursive_sorted_and_prefix_scoped(store):
    for path in ("b/2.bin", "a/1.bin", "a/sub/3.bin", "top.bin"):
        store.put(path, io.BytesIO(path.encode()))
    assert [o.path for o in store.list()] == ["a/1.bin", "a/sub/3.bin", "b/2.bin", "top.bin"]
    assert [o.path for o in store.list("a")] == ["a/1.bin", "a/sub/3.bin"]
    assert store.list("nothing") == []


def test_delete_reports_whether_it_existed(store):
    store.put("gone.bin", io.BytesIO(b"x"))
    assert store.delete("gone.bin") is True
    assert store.delete("gone.bin") is False
    assert store.stat("gone.bin") is None


@pytest.mark.parametrize("bad", ["", "/abs", "a/../b", "a//b", "./a", "a\\b", "a/" + "x" * 600])
def test_bad_paths_are_refused(store, bad):
    with pytest.raises(InvalidRemotePath):
        store.put(bad, io.BytesIO(b"x"))


# ── 各自独有的 ──────────────────────────────────────────────────────────────

def test_local_put_leaves_no_partial_file_and_stays_inside_root(tmp_path):
    store = LocalDirStore(tmp_path / "r")
    store.put("a.bin", io.BytesIO(b"x"))
    assert [p.name for p in (tmp_path / "r").iterdir()] == ["a.bin"]


def test_webdav_rejects_wrong_password_and_hides_it():
    server = FakeWebDav("/dav", ("u", "right"))
    store = WebDavStore("http://dav.test/dav", "u", "wrong-secret", transport=server.transport())
    with pytest.raises(RemoteAuthError) as raised:
        store.check()
    assert "wrong-secret" not in str(raised.value)


def test_webdav_creates_missing_parent_directories_on_put():
    server = FakeWebDav("/dav")
    store = WebDavStore("http://dav.test/dav", root="deep/root", transport=server.transport())
    store.put("x/y/z.bin", io.BytesIO(b"hi"))
    assert server.files == {"deep/root/x/y/z.bin": b"hi"}
    assert {"deep", "deep/root", "deep/root/x", "deep/root/x/y"} <= server.dirs


def test_webdav_check_creates_a_missing_root_folder():
    server = FakeWebDav("/dav")
    WebDavStore("http://dav.test/dav", root="newroot", transport=server.transport()).check()
    assert "newroot" in server.dirs


def test_webdav_handles_special_characters_in_paths():
    store = WebDavStore("http://dav.test/dav", transport=FakeWebDav("/dav").transport())
    store.put("文献 备份/2026-12 #1.bin", io.BytesIO(b"ok"))
    assert [o.path for o in store.list()] == ["文献 备份/2026-12 #1.bin"]
    assert b"".join(store.get("文献 备份/2026-12 #1.bin")) == b"ok"


def test_webdav_server_down_is_unavailable_not_a_crash():
    import httpx

    def boom(request):
        raise httpx.ConnectError("refused")

    store = WebDavStore("http://dav.test/dav", transport=httpx.MockTransport(boom))
    with pytest.raises(RemoteUnavailable):
        store.check()


def test_webdav_needs_an_http_url():
    from caps.remotestore import RemoteStoreError
    with pytest.raises(RemoteStoreError):
        WebDavStore("ftp://x")
