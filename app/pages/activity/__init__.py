"""app/pages/activity：「后台在干什么 + 有什么事在等我」的数据源。

| 文件 | 回答什么 |
|---|---|
| `page.py` | `GET /activity`：一个请求两个答案（正在跑 / 等你处理） |
| `attention.py` | 「有什么事在等我」唯一的住处（拼 job + 去重两个来源） |
| `routes_dedupe.py` | 去重复核那两条动作（2026-10-30 从 `app/pages/dedupe/` 搬来） |

`nav = None`——这不是一个页面，没有可打开的 URL，所以它不进导航
（和 `app/pages/health` 那条 `/healthz.json` 同一个形状）。界面在文献库页上画。
"""

from fastapi import APIRouter

from app.pages.activity import page, routes_dedupe

# 合并顺序无所谓：两个模块的路径互不重叠（照 `app/pages/library/__init__.py`）。
router = APIRouter()
for _module in (page, routes_dedupe):
    router.include_router(_module.router)

nav = None

__all__ = ["nav", "router"]
