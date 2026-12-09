"""远端对象存储的协议：按「路径」存取字节（迁移包、定时备份、将来的文献文件）。

和 `caps/blobstore` 的区别（别混）：blobstore 是**内容寻址**（key 由摘要定，同内容只存一份，
只在本机落盘）；这里是**路径寻址**（调用方自己决定叫什么、放哪个目录），后端可以是别人的服务器
（WebDAV / OneDrive / 对象存储）或本地目录。协议只在这里声明，实现在 `adapters/remote/`，
由装配层（`app/`）按用户配置注入。

约定：
  - 路径用 `/` 分隔的相对路径（`backups/2026-12-07/db.enc`），不许 `..`、前导 `/`、空段。
  - `put` 的来源必须可 `seek`（要先知道大小：很多 WebDAV 服务器不收分块传输）。
  - `list` 返回前缀下**所有文件**（递归），按路径升序；目录不单独列出。
  - 网络/服务端问题统一成这里的几个异常，消息给人看，**不含密码/令牌**。
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import BinaryIO, Protocol, runtime_checkable

CHUNK_SIZE = 1 << 20
MAX_PATH_CHARS = 512


class RemoteStoreError(Exception):
    """远端存储出错的基类。"""


class RemoteNotFound(RemoteStoreError):
    """路径上没有东西。"""


class RemoteAuthError(RemoteStoreError):
    """用户名/密码/令牌不对，或没有权限。"""


class RemoteUnavailable(RemoteStoreError):
    """连不上、超时、服务端 5xx：稍后重试可能就好。"""


class RemoteExists(RemoteStoreError):
    """目标路径上已经有文件（`move` 不覆盖）。"""


class InvalidRemotePath(RemoteStoreError, ValueError):
    """路径不合法（穿越、绝对路径、空段……）。"""


@dataclass(frozen=True)
class RemoteObject:
    path: str
    size: int
    modified: datetime | None = None


def validate_path(path: str) -> str:
    """校验并原样返回路径；不合法抛 `InvalidRemotePath`。同时是路径穿越的防线。"""
    if not path or len(path) > MAX_PATH_CHARS:
        raise InvalidRemotePath("路径不能为空，且不能超过 512 个字符")
    if path.startswith("/") or "\\" in path or any(ord(c) < 32 for c in path):
        raise InvalidRemotePath(f"路径必须是相对路径，不含反斜杠和控制字符：{path!r}")
    for part in path.split("/"):
        if part in ("", ".", ".."):
            raise InvalidRemotePath(f"路径里不许有空段、'.'、'..'：{path!r}")
    return path


def source_size(source: BinaryIO) -> int:
    """可 seek 的来源的剩余字节数（从当前位置到末尾），读完后位置回到起点。"""
    start = source.tell()
    end = source.seek(0, 2)
    source.seek(start)
    return end - start


@runtime_checkable
class RemoteStore(Protocol):
    def check(self) -> None:
        """测试连接：配置/凭据对不对、根目录能不能用。有问题抛 `RemoteStoreError` 的子类。"""

    def put(self, path: str, source: BinaryIO) -> RemoteObject:
        """把 `source`（从当前位置读到末尾）存成 `path`；已存在就覆盖；中间目录自动建。"""

    def get(self, path: str) -> Iterator[bytes]:
        """分块读出内容。没有就抛 `RemoteNotFound`。"""

    def stat(self, path: str) -> RemoteObject | None:
        """文件信息；没有返回 None。"""

    def list(self, prefix: str = "") -> list[RemoteObject]:
        """前缀（目录）下所有文件，递归，按路径升序。前缀不存在返回空列表。"""

    def delete(self, path: str) -> bool:
        """删文件。True=真删了，False=本来就没有。"""

    def move(self, source: str, target: str) -> None:
        """在远端内部改路径（不下载不重传）。中间目录自动建。
        `source` 没有抛 `RemoteNotFound`；`target` 已有文件抛 `RemoteExists`，不覆盖。"""
