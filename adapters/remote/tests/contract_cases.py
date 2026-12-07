"""`RemoteStore` 的契约用例：每个适配器的测试文件继承 `RemoteStoreContract` 并提供 `store` fixture。
本文件不以 test_ 开头，不会被单独收集；删掉任何一个适配器都不影响其余测试。"""

import io

import pytest

from caps.remotestore import InvalidRemotePath, RemoteNotFound, RemoteStore


class RemoteStoreContract:
    def test_implements_the_protocol(self, store):
        assert isinstance(store, RemoteStore)


    def test_put_get_roundtrip_and_overwrite(self, store):
        store.check()
        result = store.put("a/b/file.bin", io.BytesIO(b"hello"))
        assert (result.path, result.size) == ("a/b/file.bin", 5)
        assert b"".join(store.get("a/b/file.bin")) == b"hello"
        store.put("a/b/file.bin", io.BytesIO(b"hello again"))
        assert b"".join(store.get("a/b/file.bin")) == b"hello again"


    def test_put_reads_from_the_current_position(self, store):
        source = io.BytesIO(b"HEADERbody")
        source.seek(6)
        assert store.put("x.bin", source).size == 4
        assert b"".join(store.get("x.bin")) == b"body"


    def test_large_file_is_chunked_on_read(self, store):
        data = b"z" * (3 * (1 << 20) + 17)
        store.put("big.bin", io.BytesIO(data))
        chunks = list(store.get("big.bin"))
        assert b"".join(chunks) == data and len(chunks) >= 3


    def test_stat_missing_and_present(self, store):
        assert store.stat("nope.bin") is None
        store.put("d/e.bin", io.BytesIO(b"123"))
        info = store.stat("d/e.bin")
        assert info is not None and info.size == 3
        assert store.stat("d") is None          # 目录不是文件


    def test_get_missing_raises(self, store):
        with pytest.raises(RemoteNotFound):
            list(store.get("missing.bin"))


    def test_list_is_recursive_sorted_and_prefix_scoped(self, store):
        for path in ("b/2.bin", "a/1.bin", "a/sub/3.bin", "top.bin"):
            store.put(path, io.BytesIO(path.encode()))
        assert [o.path for o in store.list()] == ["a/1.bin", "a/sub/3.bin", "b/2.bin", "top.bin"]
        assert [o.path for o in store.list("a")] == ["a/1.bin", "a/sub/3.bin"]
        assert store.list("nothing") == []


    def test_delete_reports_whether_it_existed(self, store):
        store.put("gone.bin", io.BytesIO(b"x"))
        assert store.delete("gone.bin") is True
        assert store.delete("gone.bin") is False
        assert store.stat("gone.bin") is None


    @pytest.mark.parametrize("bad", ["", "/abs", "a/../b", "a//b", "./a", "a\\b", "a/" + "x" * 600])
    def test_bad_paths_are_refused(self, store, bad):
        with pytest.raises(InvalidRemotePath):
            store.put(bad, io.BytesIO(b"x"))


