"""注册表：加页面 = 新建 app/pages/<x>/ 目录，加 API 客户端 = 新建 app/api/<x>/ 目录，
都不用改 shell。

每个 app/pages/<x>/__init__.py 需导出：
    router : APIRouter
    nav    : NavItem | None   —— None 表示该页不进导航（如纯 API 页）

另外导出 extension_manifest()：给浏览器扩展读的安全子集（只有导航元数据，
没有任何 secret）。旧实现的 frontend/manifest.py + /api/frontend/features 就是这个形状。
"""

import importlib
import pkgutil
from dataclasses import asdict, dataclass

from fastapi import APIRouter

import app.api
import app.pages


@dataclass(frozen=True)
class NavItem:
    key: str
    label: str
    path: str
    icon: str = "circle"
    order: int = 100
    requires: str | None = None  # 需要的权限；None = 登录即可


@dataclass(frozen=True)
class Page:
    key: str
    router: APIRouter
    nav: NavItem | None


def discover() -> list[Page]:
    """扫 app/pages/ 下每个子包，取出 router + nav。"""
    pages: list[Page] = []
    for info in pkgutil.iter_modules(app.pages.__path__):
        if not info.ispkg or info.name.startswith("_"):
            continue
        module = importlib.import_module(f"app.pages.{info.name}")
        router = getattr(module, "router", None)
        if router is None:
            raise RuntimeError(f"app/pages/{info.name} 没有导出 router")
        pages.append(Page(key=info.name, router=router, nav=getattr(module, "nav", None)))
    pages.sort(key=lambda p: (p.nav.order if p.nav else 999, p.key))
    return pages


def discover_apis() -> list[APIRouter]:
    """扫 app/api/ 下每个子包，取出 router。

    和 `discover()` 同一个道理：原来 `app/main.py` 里写死了一句
    `from app.api.extension import router`，于是"加一个客户端"要改 shell，
    和本模块开头那条"加页面不改 shell"的承诺自相矛盾。副作用还更隐蔽——
    `scripts/lint.sh` 的规则 7（删掉任一 adapter/feature 其余 pytest 仍须全绿）
    会因为这句写死的 import 失败：挪走 features/extension_dist 之后
    app/api/extension 自己 import 不动，而 app/main.py 又无条件 import 它，
    于是**每一个页面的测试**跟着炸，看起来像"这个 feature 不可插拔"。
    """
    routers: list[APIRouter] = []
    for info in sorted(pkgutil.iter_modules(app.api.__path__), key=lambda i: i.name):
        if not info.ispkg or info.name.startswith("_"):
            continue
        module = importlib.import_module(f"app.api.{info.name}")
        router = getattr(module, "router", None)
        if router is None:
            raise RuntimeError(f"app/api/{info.name} 没有导出 router")
        routers.append(router)
    return routers


def nav_items(pages: list[Page]) -> list[NavItem]:
    return [p.nav for p in pages if p.nav is not None]


def extension_manifest(pages: list[Page]) -> list[dict]:
    """给扩展读的安全子集：只有导航元数据。"""
    return [asdict(item) for item in nav_items(pages)]
