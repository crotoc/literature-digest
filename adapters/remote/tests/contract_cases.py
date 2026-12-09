"""`RemoteStore` 的契约用例：每个适配器的测试文件继承 `RemoteStoreContract` 并提供 `store` fixture。
本文件不以 test_ 开头，不会被单独收集；删掉任何一个适配器都不影响其余测试。"""

import io

import pytest

from caps.remotestore import InvalidRemotePath, RemoteExists, RemoteNotFound


class RemoteStoreContract:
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


    def test_move_renames_inside_the_store_and_builds_folders(self, store):
        store.put("old/x.bin", io.BytesIO(b"payload"))
        store.move("old/x.bin", "new/deeper/y.bin")
        assert store.stat("old/x.bin") is None
        assert b"".join(store.get("new/deeper/y.bin")) == b"payload"

    def test_move_never_overwrites_and_needs_a_source(self, store):
        store.put("a.bin", io.BytesIO(b"1"))
        store.put("b.bin", io.BytesIO(b"2"))
        with pytest.raises(RemoteExists):
            store.move("a.bin", "b.bin")
        assert b"".join(store.get("b.bin")) == b"2" and store.stat("a.bin") is not None
        with pytest.raises(RemoteNotFound):
            store.move("missing.bin", "c.bin")

    @pytest.mark.parametrize("bad", ["/abs", "a/../b"])
    def test_bad_paths_are_refused(self, store, bad):
        with pytest.raises(InvalidRemotePath):
            store.put(bad, io.BytesIO(b"x"))


