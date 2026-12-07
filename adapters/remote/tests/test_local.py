import io

import pytest

from adapters.remote.local import LocalDirStore
from adapters.remote.tests.contract_cases import RemoteStoreContract


class TestLocalDirStore(RemoteStoreContract):
    @pytest.fixture()
    def store(self, tmp_path):
        return LocalDirStore(tmp_path / "remote")

    def test_put_leaves_no_partial_file(self, tmp_path):
        store = LocalDirStore(tmp_path / "r")
        store.put("a.bin", io.BytesIO(b"x"))
        assert [p.name for p in (tmp_path / "r").iterdir()] == ["a.bin"]
