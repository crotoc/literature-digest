"""app/api 的共用依赖：API 客户端的认证。

这里只放**所有 API 客户端都要的那一件事**——拿着 token 换账号。每个客户端
自己的业务依赖留在自己的包里。

为什么不放 `app/shell/deps.py`：`app/shell` 被所有页面 import，往它里面加一条
对某个 feature 的 import，那个 feature 就再也删不掉（lint 规则 7）。2026-10-27
的 `app/shell/naming.py` 正是这么炸的（§63.2）。`app/api/deps.py` 只被 app/api
下面的客户端 import，规则 7 搜依赖方时本来就连 `app/api` 一起搜。
"""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.shell.deps import db
from domain.accounts import (
    AccountNotFound,
    InvalidCredentials,
    TokenNotFound,
    TokenRevoked,
    get_account,
    verify_api_token,
)
from infra.db import bind_account


async def get_api_account(request: Request, session: Session = Depends(db)) -> dict:
    """从 `Authorization: Bearer <token>`（或 `X-Api-Key: <token>`）认证。

    token 由 `domain/accounts` 哈希存储（只存 sha256 + 12 位查找前缀）、可命名、
    可单独吊销；这里只认它，不碰 session cookie——API 客户端是独立客户端，
    不复用网页登录态。

    ★ **只认请求头，不认 query 参数。** radarr/prowlarr 那类工具允许
    `?apikey=xxx`，但 URL 会进服务器日志、浏览器历史和 Referer，而这个 token
    等于整个账号。这和"分享链接的 token 绝不放进 URL"是同一条规矩。

    `X-Api-Key` 只是为了 curl 顺手，和 Bearer **完全同一条校验路径**——不是
    第二个住处，就是先把两种写法归一成一个 token 字符串。
    """
    token = ""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]
    elif not auth_header:
        token = request.headers.get("X-Api-Key", "")
    if not token:
        raise HTTPException(status_code=401, detail="missing or invalid Authorization")

    try:
        api_token_dto = verify_api_token(session, token)
        account = get_account(session, api_token_dto.account_id)
    except (TokenNotFound, TokenRevoked, InvalidCredentials, AccountNotFound):
        raise HTTPException(status_code=401, detail="invalid token") from None
    # 这里不兜底裸 `except Exception`：那样会把真实的服务端错误（比如撞上
    # SQLite `database is locked`）也报成 401，调用方（包括扩展自己）会把
    # "服务器刚好有点问题，值得重试"误判成"token 不对，不用再试了"——实测
    # 抓到过（§97）：扩展把一次瞬时的锁等超时当场放弃那条 job，不等下一轮
    # `/pending` 都不会；而这类错误本该走未捕获异常的老路（`app/shell/
    # middleware.py` 的 `except Exception` 记日志、回 500），好让调用方知道
    # "不是你的问题，重试大概率会好"。

    bind_account(session, account.id)
    return {"account_id": account.id, "account": account}
