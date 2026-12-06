"""`/ai`：桌面 AI 控制页 + 它的四个小接口（轮询、发消息、点按钮、删会话）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.shell.deps import current_account, db
from app.shell.registry import NavItem
from app.shell.templating import templates
from domain.accounts import AccountDTO
from domain.ai_control import (
    RoomNotFound,
    delete_room,
    list_messages,
    list_rooms,
    post_user_button,
    post_user_text,
)

router = APIRouter()
nav = NavItem(key="ai_control", label="AI 控制", path="/ai", icon="chat", order=5)

_UNAUTHORIZED = JSONResponse({"detail": "请先登录"}, status_code=401)


def _room_param(value: int | None) -> int | None:
    """前端用 0/缺省表示「命令」那一栏。"""
    return value or None


def _rooms_json(session, account_id: int) -> list[dict]:
    return [{"id": r.id, "title": r.title, "status": r.status}
            for r in list_rooms(session, account_id=account_id)]


@router.get("/ai", response_class=HTMLResponse)
def ai_control_page(
    request: Request, room: int | None = Query(None),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    room_id = _room_param(room)
    try:
        list_messages(session, account_id=account.id, room_id=room_id, limit=1)   # 只为核对归属
    except RoomNotFound:
        return RedirectResponse("/ai", status_code=303)
    return templates.TemplateResponse(request, "ai_control/index.html", {
        "active_nav": "ai_control", "room_id": room_id or 0,
        "rooms": _rooms_json(session, account.id),
    })


@router.get("/ai/poll")
def ai_control_poll(
    room: int | None = Query(None), after: int = Query(0),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return _UNAUTHORIZED
    try:
        messages = list_messages(session, account_id=account.id, room_id=_room_param(room), after_id=after)
    except RoomNotFound:
        return JSONResponse({"detail": "会话不存在"}, status_code=404)
    return {
        "messages": [{"id": m.id, "direction": m.direction, "body": m.body,
                      "buttons": m.buttons, "buttons_used": m.buttons_used} for m in messages],
        "rooms": _rooms_json(session, account.id),
    }


@router.post("/ai/send")
def ai_control_send(
    text: str = Form(""), room: int | None = Form(None),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return _UNAUTHORIZED
    room_id = _room_param(room)
    try:
        if room_id is not None:
            rooms = {r.id: r for r in list_rooms(session, account_id=account.id)}
            if room_id in rooms and rooms[room_id].status == "closed":
                return JSONResponse({"detail": "这个会话已结束，回「命令」栏重新开聊"}, status_code=409)
        message = post_user_text(session, account_id=account.id, room_id=room_id, text=text)
    except RoomNotFound:
        return JSONResponse({"detail": "会话不存在"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)
    session.commit()
    return {"id": message.id}


@router.post("/ai/button")
def ai_control_button(
    data: str = Form(...), message_id: int = Form(...), room: int | None = Form(None),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return _UNAUTHORIZED
    try:
        post_user_button(session, account_id=account.id, room_id=_room_param(room),
                         data=data, message_id=message_id)
    except RoomNotFound as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    session.commit()
    return {"ok": True}


@router.post("/ai/rooms/{room_id}/delete")
def ai_control_delete_room(
    room_id: int, account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return _UNAUTHORIZED
    try:
        delete_room(session, account_id=account.id, room_id=room_id)
    except RoomNotFound:
        return JSONResponse({"detail": "会话不存在"}, status_code=404)
    session.commit()
    return {"ok": True}
