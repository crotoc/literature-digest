import io

import pytest

from caps.remotestore import InvalidRemotePath, RemoteNotFound, RemoteStore, source_size, validate_path
from caps.remotestore.testing import MemoryRemoteStore


@pytest.mark.parametrize("good", ["a", "a/b/c.bin", "文献 备份/2026-12 #1.bin"])
def test_good_paths_pass_through(good):
    assert validate_path(good) == good


@pytest.mark.parametrize("bad", ["", "/abs", "a/../b", "a//b", "./a", "a\\b", "a/", "x" * 513])
def test_bad_paths_are_refused(bad):
    with pytest.raises(InvalidRemotePath):
        validate_path(bad)


def test_source_size_is_the_remaining_bytes_and_keeps_the_position():
    source = io.BytesIO(b"HEADERbody")
    source.seek(6)
    assert source_size(source) == 4 and source.tell() == 6


def test_memory_store_follows_the_protocol():
    store = MemoryRemoteStore()
    assert isinstance(store, RemoteStore)
    store.put("a/b.bin", io.BytesIO(b"x"))
    assert [o.path for o in store.list("a")] == ["a/b.bin"] and store.delete("a/b.bin")
    with pytest.raises(RemoteNotFound):
        list(store.get("a/b.bin"))
