"""内存实现——**只供测试**（和各适配器共用同一套契约测试，见 tests/test_contract.py）。"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import BinaryIO

from caps.remotestore.contract import CHUNK_SIZE, RemoteExists, RemoteNotFound, RemoteObject, validate_path


class MemoryRemoteStore:
    def __init__(self) -> None:
        self.files: dict[str, tuple[bytes, datetime]] = {}

    def check(self) -> None:
        return None

    def put(self, path: str, source: BinaryIO) -> RemoteObject:
        validate_path(path)
        data = source.read()
        self.files[path] = (data, datetime.now(UTC).replace(tzinfo=None))
        return RemoteObject(path, len(data), self.files[path][1])

    def get(self, path: str) -> Iterator[bytes]:
        validate_path(path)
        if path not in self.files:
            raise RemoteNotFound(path)
        data = self.files[path][0]
        for i in range(0, len(data), CHUNK_SIZE):
            yield data[i:i + CHUNK_SIZE]

    def stat(self, path: str) -> RemoteObject | None:
        validate_path(path)
        if path not in self.files:
            return None
        data, modified = self.files[path]
        return RemoteObject(path, len(data), modified)

    def list(self, prefix: str = "") -> list[RemoteObject]:
        if prefix:
            validate_path(prefix)
        base = prefix.rstrip("/") + "/" if prefix else ""
        return [RemoteObject(p, len(d), m) for p, (d, m) in sorted(self.files.items()) if p.startswith(base)]

    def delete(self, path: str) -> bool:
        validate_path(path)
        return self.files.pop(path, None) is not None

    def move(self, source: str, target: str) -> None:
        validate_path(source)
        validate_path(target)
        if source not in self.files:
            raise RemoteNotFound(source)
        if target in self.files:
            raise RemoteExists(target)
        self.files[target] = self.files.pop(source)
