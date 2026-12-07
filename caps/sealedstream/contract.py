"""用口令加密/解密一整条字节流（迁移包、备份）。可以边读边写，不需要把整个包放进内存。

格式（`SMSEAL1`）：
    魔数 8 字节 | scrypt 参数 3 字节(log2 N, r, p) | 盐 16 | 随机数前缀 4
    然后是若干块：标志 1 字节（0=后面还有，1=最后一块）| 密文长度 4 字节 | AES-256-GCM 密文（含 16 字节认证标签）
  - 每块 1 MiB 明文；随机数 = 前缀 + 8 字节块序号，所以块不能被重排、复制；
  - 头部和「是不是最后一块」都进了认证数据：改头、截断（缺最后一块）、在末尾追加，都会被发现；
  - 口令错和数据坏分开报：第一块解不开 = `WrongPassphrase`，之后的块解不开 = `SealedStreamCorrupt`。

库用 `cryptography`（项目已有依赖），自己只拼块格式，不自造密码学原语。
"""

from __future__ import annotations

import os
import struct
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"SMSEAL1\n"
CHUNK_SIZE = 1 << 20
MIN_PASSPHRASE_CHARS = 12
_LOG2_N, _R, _P = 15, 8, 1
_SALT_BYTES, _PREFIX_BYTES = 16, 4
_HEADER_BYTES = len(MAGIC) + 3 + _SALT_BYTES + _PREFIX_BYTES
_TAG_BYTES = 16


class SealedStreamError(Exception):
    """本模块所有异常的基类。"""


class WeakPassphrase(SealedStreamError, ValueError):
    """口令太短。"""


class NotSealed(SealedStreamError):
    """这不是 SMSEAL1 文件。"""


class WrongPassphrase(SealedStreamError):
    """口令不对（或者文件从第一块起就坏了）。"""


class SealedStreamCorrupt(SealedStreamError):
    """文件被截断、被篡改或损坏。"""


def _key(passphrase: str, salt: bytes, log2_n: int, r: int, p: int) -> bytes:
    return Scrypt(salt=salt, length=32, n=1 << log2_n, r=r, p=p).derive(passphrase.encode("utf-8"))


def _nonce(prefix: bytes, counter: int) -> bytes:
    return prefix + struct.pack(">Q", counter)


def check_passphrase(passphrase: str) -> None:
    if len(passphrase or "") < MIN_PASSPHRASE_CHARS:
        raise WeakPassphrase(f"口令至少 {MIN_PASSPHRASE_CHARS} 个字符")


class SealWriter:
    """文件式写入器：`write()` 进明文，密文写到 `dst`。**必须 `close()`**（写出最后一块），
    否则读的时候会判成被截断。不关闭 `dst`。可用 `with`。"""

    def __init__(self, dst: BinaryIO, passphrase: str) -> None:
        check_passphrase(passphrase)
        salt, prefix = os.urandom(_SALT_BYTES), os.urandom(_PREFIX_BYTES)
        self._header = MAGIC + bytes([_LOG2_N, _R, _P]) + salt + prefix
        self._aead = AESGCM(_key(passphrase, salt, _LOG2_N, _R, _P))
        self._prefix = prefix
        self._dst = dst
        self._dst.write(self._header)
        self._buffer = bytearray()
        self._counter = 0
        self.closed = False

    def writable(self) -> bool:
        return True

    def write(self, data: bytes) -> int:
        if self.closed:
            raise ValueError("写入器已关闭")
        self._buffer += data
        while len(self._buffer) > CHUNK_SIZE:            # 留一点给最后一块：缓冲里恒有数据可作 final
            self._emit(bytes(self._buffer[:CHUNK_SIZE]), final=False)
            del self._buffer[:CHUNK_SIZE]
        return len(data)

    def flush(self) -> None:
        return None

    def _emit(self, plain: bytes, *, final: bool) -> None:
        flag = b"\x01" if final else b"\x00"
        cipher = self._aead.encrypt(_nonce(self._prefix, self._counter), plain, self._header + flag)
        self._dst.write(flag + struct.pack(">I", len(cipher)) + cipher)
        self._counter += 1

    def close(self) -> None:
        if not self.closed:
            self._emit(bytes(self._buffer), final=True)
            self._buffer.clear()
            self.closed = True

    def __enter__(self) -> SealWriter:
        return self

    def __exit__(self, exc_type, *_rest) -> None:
        if exc_type is None:
            self.close()


class SealReader:
    """文件式读取器：`read(n)` 出明文。口令错在**构造时**就报（先解第一块）。"""

    def __init__(self, src: BinaryIO, passphrase: str) -> None:
        self._src = src
        head = src.read(_HEADER_BYTES)
        if len(head) < _HEADER_BYTES or not head.startswith(MAGIC):
            raise NotSealed("不是 ScholarMind 加密文件")
        log2_n, r, p = head[len(MAGIC)], head[len(MAGIC) + 1], head[len(MAGIC) + 2]
        if log2_n > 20 or r > 16 or p > 4:
            raise SealedStreamCorrupt("加密参数不合理，文件可能已损坏")
        salt = head[len(MAGIC) + 3: len(MAGIC) + 3 + _SALT_BYTES]
        self._header = head
        self._prefix = head[-_PREFIX_BYTES:]
        self._aead = AESGCM(_key(passphrase, salt, log2_n, r, p))
        self._counter = 0
        self._buffer = b""
        self._final_seen = False
        self._fill(first=True)

    def readable(self) -> bool:
        return True

    def _next_chunk(self, *, first: bool) -> bytes:
        head = self._src.read(5)
        if len(head) < 5:
            raise SealedStreamCorrupt("文件被截断（缺少结尾）")
        flag, length = head[:1], struct.unpack(">I", head[1:])[0]
        if flag not in (b"\x00", b"\x01") or not _TAG_BYTES <= length <= CHUNK_SIZE + _TAG_BYTES:
            raise SealedStreamCorrupt("文件格式损坏")
        cipher = self._src.read(length)
        if len(cipher) < length:
            raise SealedStreamCorrupt("文件被截断")
        try:
            plain = self._aead.decrypt(_nonce(self._prefix, self._counter), cipher, self._header + flag)
        except InvalidTag:
            if first:
                raise WrongPassphrase("口令不对（或文件已损坏）") from None
            raise SealedStreamCorrupt("文件内容被篡改或损坏") from None
        self._counter += 1
        if flag == b"\x01":
            self._final_seen = True
            if self._src.read(1):
                raise SealedStreamCorrupt("结尾之后还有多余数据")
        return plain

    def _fill(self, *, first: bool = False) -> bool:
        if self._final_seen:
            return False
        self._buffer += self._next_chunk(first=first)
        return True

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            while self._fill():
                pass
            data, self._buffer = self._buffer, b""
            return data
        while len(self._buffer) < size and self._fill():
            pass
        data, self._buffer = self._buffer[:size], self._buffer[size:]
        return data

    def close(self) -> None:
        return None

    def __enter__(self) -> SealReader:
        return self

    def __exit__(self, *_exc) -> None:
        return None
