"""app/pages/backups：「备份与迁移」——按账号导出（设置 / 文献库数据 / 文献文件，可勾选）、备份记录、导入。

编排在 `app/shell/backups.py`（网页、REST、Telegram 共用）。口令默认系统生成、只在创建时显示一次，
之后在记录里「输登录密码查看」。
"""

from .page import nav, router

__all__ = ["nav", "router"]
