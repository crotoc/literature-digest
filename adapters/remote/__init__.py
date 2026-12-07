"""`caps.remotestore.RemoteStore` 的实现：本地目录、WebDAV。新增后端 = 加一个实现协议的模块。"""

from adapters.remote.local import LocalDirStore
from adapters.remote.webdav import WebDavStore

__all__ = ["LocalDirStore", "WebDavStore"]
