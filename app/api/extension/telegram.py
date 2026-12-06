"""app/api/extension/telegram — 发消息到 Telegram。

`features/chat_delivery` 是这次新补的 feature（`domain/connections` 的
`telegram_destination` kind 定义了很久，但从来没有消费者，见该 feature 的
`service.py` 文件头）。这一层只做认证 → 转发 → 翻译成 JSON，不碰 SQL。

**没有做目的地管理的网页设置页**——`app/pages/settings` 刻意裁剪掉了
telegram 分区（见该文件文件头）。这次的配置入口直接开在扩展 API 上
（`POST /telegram/destinations`），因为"配一个 bot token"本来就是要跟着
扩展一起装的那一步，不额外补一个网页分区（范围见
`refs/browser-extension-v3-revival.md`）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_api_account
from app.shell.deps import db
from features.chat_delivery import (
    TelegramError,
    TelegramNotConfigured,
    add_telegram_destination,
    list_telegram_destinations,
    send_telegram_message,
)

router = APIRouter(prefix="/telegram", tags=["extension-telegram"])


class DestinationResponse(BaseModel):
    id: int
    name: str
    enabled: bool
    is_default: bool
    chat_id: str


def _destination_response(destination) -> DestinationResponse:
    return DestinationResponse(
        id=destination.id,
        name=destination.name,
        enabled=destination.enabled,
        is_default=destination.is_default,
        chat_id=str(destination.config.get("chat_id") or ""),
    )


@router.get("/destinations")
async def destinations(
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> list[DestinationResponse]:
    return [_destination_response(d) for d in list_telegram_destinations(session, auth["account_id"])]


class AddDestinationPayload(BaseModel):
    name: str = ""
    chat_id: str
    thread_id: int | None = None
    bot_token: str


@router.post("/destinations")
async def add_destination(
    payload: AddDestinationPayload,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> DestinationResponse:
    destination = add_telegram_destination(
        session,
        account_id=auth["account_id"],
        name=payload.name,
        chat_id=payload.chat_id,
        thread_id=payload.thread_id,
        bot_token=payload.bot_token,
    )
    return _destination_response(destination)


class SendPayload(BaseModel):
    text: str


@router.post("/send")
async def send(
    payload: SendPayload,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> dict:
    """发给这个账号生效的那条 Telegram 目的地。

    两种"发不出去"都翻成同一种响应形状（`{"status": "failed", "reason": ...}`），
    和 `fulltext.py` 的 `/upload` 同一条纪律——扩展侧按 `status` 字段分支，
    不用先检查 HTTP 状态码。
    """
    try:
        result = send_telegram_message(session, account_id=auth["account_id"], text=payload.text)
    except (TelegramNotConfigured, TelegramError) as error:
        return {"status": "failed", "reason": str(error)}
    return {"status": "success", "message_id": result.get("message_id")}


__all__ = ["router"]
