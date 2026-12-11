"""app/pages/drives：设置里的「网盘」——连接哪些网盘（WebDAV）、每个网盘的备份文件夹和附件文件夹、
附件存到哪一个、改了附件文件夹之后把旧文件搬过去。

备份内容、频率、份数在「备份与迁移」。逻辑在 `app/shell/storage_targets.py` 和 `attachment_sync.py`。
"""

from .page import nav, router

__all__ = ["nav", "router"]
