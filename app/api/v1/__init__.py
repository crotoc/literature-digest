"""app/api/v1 — 给脚本用的 REST 接口。

和 `app/api/extension` 并列的第二个 API 客户端。`app/shell/registry.discover_apis()`
扫 `app/api/` 下每个**子包**取 `router`，所以加这个包不用改 shell 一个字。

认证走 `app/api/deps.get_api_account`（账号自己在设置页生成的 token），和扩展
完全同一条路——token 的校验判据只有一个住处。
"""

from fastapi import APIRouter

from app.api.v1.exe import router as exe_router
from app.api.v1.works import router as works_router

router = APIRouter(prefix="/api/v1", tags=["v1"])
router.include_router(exe_router)
router.include_router(works_router)

__all__ = ["router"]
