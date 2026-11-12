"""app factory。只做装配：发现页面、挂路由、注入 nav。

import 顺序有讲究（规避清单 #2）：registry.discover() 会 import 所有页面模块，
从而 import 到所有 domain 的 models；init_db() 必须排在它之后。
"""

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.shell import registry
from app.shell.middleware import RequestContextMiddleware
from app.shell.people import display_name
from app.shell.templating import templates
from infra import logging as app_logging
from infra.config import REPO_ROOT, settings


def create_app(*, create_tables: bool | None = None) -> FastAPI:
    config = settings()
    app_logging.configure(config.log_level, config.log_file)

    application = FastAPI(title="literature-digest", docs_url=None, redoc_url=None)
    application.add_middleware(RequestContextMiddleware)

    pages = registry.discover()  # ← 这一步把所有 models import 进来
    for page in pages:
        application.include_router(page.router)

    for api_router in registry.discover_apis():
        application.include_router(api_router)

    nav = registry.nav_items(pages)
    templates.env.globals["nav_items"] = nav
    templates.env.globals["active_nav"] = None
    # ★ 作者名怎么写只有一个住处（`app/shell/people`）：模板里走这个过滤器，
    #   服务端拼 JSON（待处理栈那个 popup）走同一个函数。以前它只住在
    #   `library/_macros.html` 的宏里，去重那张页面还抄了一份。
    #   和 `nav_items` 一样**在启动时注册一次**——这一层没有按请求注入的机制。
    templates.env.filters["author_display"] = display_name

    application.mount("/static", StaticFiles(directory=REPO_ROOT / "app" / "static"), name="static")

    @application.get("/api/frontend/features")
    def frontend_features():
        """给浏览器扩展读的安全子集（无 secret）。"""
        return {"features": registry.extension_manifest(pages)}

    should_create = config.app_env == "dev" if create_tables is None else create_tables
    if should_create:
        from infra.db import init_db  # noqa: PLC0415 — 必须晚于 discover()

        init_db()

    return application


app = create_app()
