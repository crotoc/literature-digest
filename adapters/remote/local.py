"""本地目录作 `RemoteStore`：挂载的网盘目录（rclone/clouddrive 挂载点）、NAS、外接盘，或测试用。

不 import domain/features（lint 规则 2）。写入先落同目录的临时文件再 `os.replace`，
所以读的人永远看不到写了一半的文件。
"""

from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from caps.remotestore import (
    CHUNK_SIZE,
    RemoteExists,
    RemoteNotFound,
    RemoteObject,
    RemoteStoreError,
    validate_path,
)

_TMP_SUFFIX = ".part"


class LocalDirStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser()

    def _resolve(self, path: str) -> Path:
        full = (self.root / validate_path(path)).resolve()
        if self.root.resolve() not in full.parents:
            raise RemoteStoreError(f"路径跑到根目录之外了：{path!r}")
        return full

    def _object(self, path: str, full: Path) -> RemoteObject:
        stat = full.stat()
        return RemoteObject(path, stat.st_size, datetime.fromtimestamp(stat.st_mtime, UTC).replace(tzinfo=None))

    def check(self) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            probe = self.root / f".probe-{uuid.uuid4().hex}"
            probe.write_bytes(b"ok")
            probe.unlink()
        except OSError as exc:
            raise RemoteStoreError(f"目录不可写：{exc}") from exc

    def put(self, path: str, source: BinaryIO) -> RemoteObject:
        full = self._resolve(path)
        full.parent.mkdir(parents=True, exist_ok=True)
        tmp = full.with_name(f"{full.name}.{uuid.uuid4().hex}{_TMP_SUFFIX}")
        try:
            with tmp.open("wb") as out:
                shutil.copyfileobj(source, out, CHUNK_SIZE)
            os.replace(tmp, full)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            raise RemoteStoreError(f"写入失败：{exc}") from exc
        return self._object(path, full)

    def get(self, path: str) -> Iterator[bytes]:
        full = self._resolve(path)
        if not full.is_file():
            raise RemoteNotFound(path)
        with full.open("rb") as handle:
            while chunk := handle.read(CHUNK_SIZE):
                yield chunk

    def stat(self, path: str) -> RemoteObject | None:
        full = self._resolve(path)
        return self._object(path, full) if full.is_file() else None

    def list(self, prefix: str = "") -> list[RemoteObject]:
        base = self._resolve(prefix) if prefix else self.root
        if not base.is_dir():
            return []
        out = []
        for file in base.rglob("*"):
            if file.is_file() and not file.name.endswith(_TMP_SUFFIX) and not file.name.startswith(".probe-"):
                rel = file.relative_to(self.root).as_posix()
                out.append(self._object(rel, file))
        return sorted(out, key=lambda o: o.path)

    def delete(self, path: str) -> bool:
        full = self._resolve(path)
        if not full.is_file():
            return False
        full.unlink()
        return True

    def move(self, source: str, target: str) -> None:
        src, dst = self._resolve(source), self._resolve(target)
        if not src.is_file():
            raise RemoteNotFound(source)
        if dst.exists():
            raise RemoteExists(target)
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dst)
        except OSError as exc:
            raise RemoteStoreError(f"移动失败：{exc}") from exc
