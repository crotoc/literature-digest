"""隐私政策（`/privacy`）：公开页面，不用登录。

给 Google / 微软的应用登记用（OAuth 授权页要求一个隐私政策链接），也给任何想知道「这个站拿我的网盘做什么」的人看。
不进导航。
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.shell.templating import templates

router = APIRouter()
nav = None


@router.get("/privacy", response_class=HTMLResponse)
def privacy(request: Request):
    return templates.TemplateResponse(request, "privacy/index.html", {"active_nav": ""})
