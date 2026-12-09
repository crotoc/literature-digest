"""FastAPI 依赖。

service 层接收 Session、自己不造 session（四件套约定）；
造 session 的唯一职责在这里和 infra.db.session_scope。
"""

from collections.abc import Iterator
from pathlib import Path

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from caps.authn import SESSION_PURPOSE, TokenExpired, TokenInvalid, unsign
from caps.blobstore import BlobStore
from caps.httpfetch import default_resolve
from domain.accounts import (
    AccountDTO,
    AccountNotFound,
    InvalidCredentials,
    SessionNotFound,
    SessionRevoked,
    TokenNotFound,
    TokenRevoked,
    get_account,
    verify_api_token,
)
from features.accounts_auth import resume_session
from infra.config import settings
from infra.db import SessionFactory, bind_account

SESSION_COOKIE_NAME = "ld2_session"
# 30 天——登录 cookie 的 Max-Age 和 resume_session() 校验签名时的
# max_age_seconds 必须用同一个值，两处都从这个常量读，不各自写一遍。
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 30

# BlobStore(backend) 的装配点——caps/blobstore 自己不认识 adapters/storage
# （caps 禁止向上依赖），所以具体后端只能在这里注入，见
# adapters/storage/local_fs.py 模块 docstring 里写的那句话。
#
# `LocalFsBackend` 的 import 故意留在函数体里、不提到模块顶层：
# app/shell/deps.py 是整个 app 层的公共管线，每一个页面——包括完全不碰
# 附件的 health/folders——都经这个模块的 db()/current_account()。如果在
# 模块顶层 import 具体的存储后端，`scripts/lint.sh` 规则 7（"删掉任一
# adapter，其余 pytest 仍须全绿"）删掉 local_fs.py 时，deps.py 本身就会
# import 失败，拖垒*所有*页面——这不是规则 7 想测的"某个 adapter 的直接
# 依赖方崩了"，而是把一个本该可替换的存储后端做成了和 domain/accounts
# 同级的地基依赖，正好违反了 adapters/storage 自己 README 里"接口留着
# 将来接对象存储"的承诺。延迟到第一次真正调用才 import + 建单例，这个
# 单例只建一次（`LocalFsBackend.__init__` 会建目录，没必要每次请求都重新
# mkdir）。测试走 app.shell.testing 里的 dependency_overrides，根本不会
# 调到这个函数体，所以测试环境也不会依赖这次 import。
_blob_store: BlobStore | None = None


def blob_store() -> BlobStore:
    global _blob_store
    if _blob_store is None:
        from adapters.storage.local_fs import LocalFsBackend
        from app.shell.blob_cleanup import DeferredDeleteBackend, marks_dir
        root = settings().blob_root
        # 删除只记账：别的文库可能还在用同一个文件，见 blob_cleanup
        _blob_store = BlobStore(DeferredDeleteBackend(LocalFsBackend(root=root), marks_dir(root)))
    return _blob_store


def metadata_lookup_transport():
    """`features.metadata_lookup.lookup_record`/`refresh_work_metadata` 的
    `transport` 参数——生产路径返回 `None`（httpx 用默认传输，真的发网络
    请求打 Crossref/PubMed）。和 `blob_store()`/`log_file()` 同一条安全
    规则，只是这次的风险方向不同：不是"测试默认值会撞到真实部署资源"，
    而是"不走依赖注入的话，测试会真的发出网络请求"（慢、不确定、可能被
    外部 API 限流）。测试必须用 `client.app.dependency_overrides` 换成
    `httpx.MockTransport`，`app/shell/testing.py` 的 `test_client()` 已经
    给了一个不发真实请求的安全默认值，单条测试需要特定响应内容时再在
    自己的测试函数里进一步覆盖（precedent 见
    `app/pages/settings/tests/test_settings.py` 对 `log_file` 的同款用法）。
    """
    return None


def metadata_lookup_resolve():
    """配套 `metadata_lookup_transport()` 的 `resolve` 参数——生产路径用
    `caps.httpfetch.default_resolve`（真实 DNS + SSRF 防护）。`caps/` 不在
    `scripts/lint.sh` 规则 7 的可删目标里（目标只有 `adapters/*/*.py` 和
    `features/*/`），所以这个 import 不需要像 `blob_store()` 里的
    `LocalFsBackend` 那样延迟到函数体内，放模块顶层就行。
    """
    return default_resolve


def ai_llm_transport():
    """`features.tag_grouping` 的 `propose_ai_groups`/`propose_ai_duplicates`
    和 `features.ai_enrichment` 的 `assess_work`/`bulk_assess_works` 共用的
    `transport` 参数——生产路径返回 `None`（httpx 用默认传输，真的发网络
    请求打配置好的 LLM provider）。和 `metadata_lookup_transport()` 同一条
    安全规则：测试必须用 `dependency_overrides` 换成 `httpx.MockTransport`，
    否则会真的发出网络请求打 OpenAI/Anthropic 兼容端点。
    """
    return None


def ai_llm_resolve():
    """配套 `ai_llm_transport()` 的 `resolve` 参数——生产路径用
    `caps.httpfetch.default_resolve`（真实 DNS + SSRF 防护）。
    """
    return default_resolve


def telegram_transport():
    """`features.chat_delivery.send_telegram_message`/`create_forum_topic`
    的 `transport` 参数——生产路径返回 `None`（httpx 用默认传输，真的发
    网络请求打 Telegram Bot API）。和 `ai_llm_transport()`/
    `metadata_lookup_transport()` 同一条安全规则：测试必须用
    `dependency_overrides` 换成 `httpx.MockTransport`。Telegram 没有自己的
    `resolve` 依赖——`adapters/delivery/telegram` 直接用 `httpx.Client`
    默认 DNS，不走 `caps.httpfetch` 的 SSRF 防护（目的地固定是
    `api.telegram.org`，不像 Crossref/PubMed/LLM 那样 `base_url` 可配置，
    没有"用户能让它打任意内网地址"的那条攻击面）。
    """
    return None


def log_file() -> Path:
    """`features/logs_viewer` 操作的文件路径——走依赖注入而不是在页面层
    直接调 `settings().log_file`，理由和 `blob_store()` 一样：测试要能
    用 `app.dependency_overrides` 换成一个临时文件，否则 `clear_log()`
    在跑测试时会把部署环境真实的 `data/app.log` 清空（`tests/conftest.py`
    和生产 `.env` 都没有单独配 `LOG_FILE`，两者解析到的是同一个默认路径）。
    """
    return settings().log_file


def db() -> Iterator[Session]:
    session = SessionFactory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def current_account(request: Request, session: Session = Depends(db)) -> AccountDTO | None:
    """从请求的会话 cookie 恢复当前账号。

    没带 cookie、签名过期/不符、或会话行已经不存在/被吊销，统一返回
    None，不抛异常——"要不要登录"是各页面自己的事（重定向到 /login 还是
    允许匿名访问），这一层只负责交出"现在有没有一个有效会话"这个事实。
    """
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    try:
        account = resume_session(
            session,
            cookie_token=token,
            session_secret=settings().app_secret_key,
            max_age_seconds=SESSION_MAX_AGE_SECONDS,
        )
        bind_account(session, account.id)          # 之后账号库的表都指到他自己的库
        return account
    except (TokenExpired, TokenInvalid, SessionNotFound, SessionRevoked, AccountNotFound):
        return None


def current_account_or_api(request: Request, session: Session = Depends(db)) -> AccountDTO | None:
    """跟 `current_account` 同一个契约（认不出来就回 `None`，不抛异常），但没有
    有效登录 cookie 时再退一步认 `Authorization: Bearer <token>`（或
    `X-Api-Key: <token>`）——跟 `app/api/deps.get_api_account` 认的是同一条
    token、同一张 `api_tokens` 表，这里只是换一种"认不出来"的报法：回 `None`
    交给页面自己决定重定向到 `/login` 还是别的，不是抛 401（页面路由本来就是
    这么处理"没登录"的，保持一致）。

    ★ **只给"既要给人在浏览器里点、也要给脚本/自动化带 token 调"的页面路由
    用**（目前是 `routes_fulltext.py` 的 `initiate`/`resume`）——这两个本来就是
    自动化下载流水线天然要触达的两步（排队 + "现在可以解验证码了"），而后者
    `app/api/v1` 压根没有对应的 API（`cmd=fulltext` 批量接口撞墙就直接判失败，
    不会把单篇交给人工），之前只能靠 session cookie，等于自动化脚本必须先伪造
    一个登录态——改成认 API token 之后，拿着 token 的调用方不用再碰 cookie。
    大多数页面路由只服务浏览器里的人，继续用 `current_account` 就够，不要
    无差别替换成这个。
    """
    account = current_account(request, session)
    if account is not None:
        return account
    token = ""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]
    elif not auth_header:
        token = request.headers.get("X-Api-Key", "")
    if not token:
        return None
    try:
        api_token_dto = verify_api_token(session, token)
        account = get_account(session, api_token_dto.account_id)
    except (TokenNotFound, TokenRevoked, InvalidCredentials, AccountNotFound):
        return None
    bind_account(session, account.id)
    return account


def current_session_id(request: Request) -> int | None:
    """解出当前会话 cookie 对应的会话行 id，只校验签名、不查库。

    专给 /logout 用——注销要吊销的是"这个 cookie 现在指向的会话"，不关心
    它是否已经失效（失效了就什么都不用做，和 logout() 本身的幂等性
    一致）。大多数页面应该用 current_account，不要用这个。
    """
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    try:
        session_id_str = unsign(
            token,
            secret=settings().app_secret_key,
            max_age_seconds=SESSION_MAX_AGE_SECONDS,
            purpose=SESSION_PURPOSE,
        )
        return int(session_id_str)
    except (TokenExpired, TokenInvalid, ValueError):
        return None
