"""app/api/extension — 浏览器扩展作为第二客户端的 API 端点。

扩展不是 feature，是独立客户端。装配层在这里横跨多个 feature：
- fulltext.py：全文下载命令循环（/next /observe /upload）
- dist.py：扩展源码分发（/download）
- works.py：加入文献库 + 查重（/library/add /library/state）
- ai.py：AI 总结（/ai/assess）
- telegram.py：发消息（/telegram/send）
- attachments.py：右键附加到当前文献 + 手动打标签/选文件夹

2026-11-17 补的后面这四个文件：`refs/v2-module-architecture.md` 当年就规划
了 `works.py`/`ai.py`/`telegram.py`，重构时只落地了 `fulltext.py`/`dist.py`
——页面内面板跟着被删掉了，这次（`browser-extension-v3-revival.md`）补上。
"""

from fastapi import APIRouter

from app.api.extension.ai import router as ai_router
from app.api.extension.attachments import router as attachments_router
from app.api.extension.dist import router as dist_router
from app.api.extension.fulltext import router as fulltext_router
from app.api.extension.telegram import router as telegram_router
from app.api.extension.works import router as works_router

router = APIRouter(prefix="/api/extension", tags=["extension"])
router.include_router(fulltext_router)
router.include_router(dist_router)
router.include_router(works_router)
router.include_router(ai_router)
router.include_router(telegram_router)
router.include_router(attachments_router)

__all__ = ["router"]
