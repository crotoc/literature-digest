import pytest

from adapters.storage.local_fs import LocalFsBackend
from caps.blobstore import BlobStore

KEY = "sha256/ab/cd/" + "ab" * 32


def _backend(tmp_path):
    return LocalFsBackend(root=tmp_path / "blobs")


# ── open_write / finalize ────────────────────────────────────────────────


def test_finalize_dedup_when_key_already_exists(tmp_path):
    backend = _backend(tmp_path)

    h1, p1 = backend.open_write()
    h1.write(b"first write")
    h1.close()
    assert backend.finalize(p1, KEY) is True

    h2, p2 = backend.open_write()
    h2.write(b"second write with different bytes")
    h2.close()
    second_result = backend.finalize(p2, KEY)

    assert second_result is False
    # 已经落位的那份内容不会被第二次写入覆盖
    with backend.open_read(KEY) as f:
        assert f.read() == b"first write"


# ── abort ────────────────────────────────────────────────────────────────


def test_abort_removes_temp_file(tmp_path):
    backend = _backend(tmp_path)
    handle, pending = backend.open_write()
    handle.write(b"abandoned")
    handle.close()

    backend.abort(pending)
    assert not (tmp_path / "blobs" / ".tmp" / pending).exists()


# ── open_read / exists / size ─────────────────────────────────────────────


def test_open_read_missing_key_raises_keyerror(tmp_path):
    backend = _backend(tmp_path)
    with pytest.raises(KeyError):
        backend.open_read(KEY)


# ── 和真实 BlobStore 的集成（确认协议对得上，不是只对单测友好） ───────────


def test_integrates_with_real_blobstore(tmp_path):
    store = BlobStore(_backend(tmp_path))

    first = store.put(b"paper abstract text")
    assert first.deduplicated is False

    second = store.put(b"paper abstract text")
    assert second.deduplicated is True
    assert second.digest == first.digest

    with store.open(first.digest) as f:
        assert f.read() == b"paper abstract text"

    assert store.delete(first.digest) is True
    assert store.exists(first.digest) is False
