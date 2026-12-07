import io

import httpx
import pytest

from adapters.remote.tests.contract_cases import RemoteStoreContract
from adapters.remote.tests.fake_webdav import FakeWebDav
from adapters.remote.webdav import WebDavStore
from caps.remotestore import RemoteAuthError, RemoteStoreError, RemoteUnavailable


class TestWebDavStore(RemoteStoreContract):
    @pytest.fixture()
    def store(self):
        return WebDavStore("http://dav.test/dav", "u", "p", root="scholarmind",
                           transport=FakeWebDav("/dav", ("u", "p")).transport())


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
    def boom(request):
        raise httpx.ConnectError("refused")

    store = WebDavStore("http://dav.test/dav", transport=httpx.MockTransport(boom))
    with pytest.raises(RemoteUnavailable):
        store.check()


def test_webdav_needs_an_http_url():
    with pytest.raises(RemoteStoreError):
        WebDavStore("ftp://x")
