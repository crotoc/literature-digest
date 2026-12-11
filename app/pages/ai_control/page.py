"""`/ai`：桌面 AI 控制页 + 它的小接口（轮询、发消息、点按钮、删会话、命令对话目录、聊文献会话嵌入的聊天面板地址）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.bot.config import mirror_target
from app.shell.chat_rooms import drop_room_for_thread, release_topic, restore_topic
from app.shell.deps import current_account, db
from app.shell.liburl import library_path
from app.shell.registry import NavItem
from app.shell.templating import local_time, templates
from app.shell.tenant import bind_library_of_thread
from domain.accounts import AccountDTO
from domain.ai_control import (
    RoomNotFound,
    SegmentDTO,
    SegmentNotFound,
    archive_room,
    delete_room,
    get_room,
    get_segment,
    latest_by_room,
    list_messages,
    list_recent,
    list_rooms,
    list_segments,
    post_user_button,
    post_user_text,
    reopen_room,
    search_rooms,
    segment_messages,
    sync_segments,
)
from domain.chat_threads import ChatThreadNotFound, delete_thread, get_thread
from domain.libraries import LibraryNotFound, get_library, resolve_scope
from domain.works import WorkNotFound, get_work
from features.chat_delivery import delete_topic_for_destination

router = APIRouter()
nav = NavItem(key="ai_control", label="AI 控制", path="/ai", icon="chat", order=5)

_UNAUTHORIZED = JSONResponse({"detail": "请先登录"}, status_code=401)


PAGE_SIZE = 50   # 一次给浏览器多少条；命令栏会一直变长，不能每次读全部
SEGMENT_PAGE_SIZE = 30   # 目录一次给多少段


def _message_json(m) -> dict:
    return {"id": m.id, "direction": m.direction, "kind": m.kind, "body": m.body, "origin": m.origin,
            "buttons": m.buttons, "buttons_used": m.buttons_used}


def _room_param(value: int | None) -> int | None:
    """前端用 0/缺省表示「命令」那一栏。"""
    return value or None


def _room_json(r) -> dict:
    return {"id": r.id, "title": r.title, "status": r.status,
            "telegram": r.telegram_state in ("linked", "closed"),
            "paper": r.chat_thread_id is not None}     # 聊文献的会话：页面嵌文献库的聊天面板


def _rooms_json(session, account_id: int, keep: int | None = None) -> list[dict]:
    """侧栏里的会话：用户关闭（收起）的不列，除非正看着它（`keep`）。"""
    return [_room_json(r) for r in list_rooms(session, account_id=account_id)
            if r.status != "archived" or r.id == keep]


def _latest_json(session, account_id: int) -> dict[str, dict]:
    """每个会话最新一条消息的 id 和方向（键是会话 id，"0" = 命令栏）：页面用它画未读点和「思考中」。"""
    return {str(room_id or 0): {"id": message_id, "direction": direction}
            for room_id, (message_id, direction) in latest_by_room(session, account_id=account_id).items()}


def _mirror(session, account_id: int) -> bool:
    """账号开着 Telegram 命令机器人 → 桌面上说的话要同时显示到 Telegram。"""
    return mirror_target(session, account_id) is not None


@router.get("/ai", response_class=HTMLResponse)
def ai_control_page(
    request: Request, room: int | None = Query(None),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    room_id = _room_param(room)
    try:
        recent, has_more = list_recent(session, account_id=account.id, room_id=room_id, limit=PAGE_SIZE)
    except RoomNotFound:
        return RedirectResponse("/ai", status_code=303)
    return templates.TemplateResponse(request, "ai_control/index.html", {
        "active_nav": "ai_control", "room_id": room_id or 0,
        # 最近一页随页面一起给：打开页面时整段对话第一帧就在，不用等一次轮询再画（之后切标签在页面内完成）
        "initial": [_message_json(m) for m in recent], "has_more": has_more,
        "rooms": _rooms_json(session, account.id, room_id), "mirror": _mirror(session, account.id),
        "latest": _latest_json(session, account.id),
    })


@router.get("/ai/poll")
def ai_control_poll(
    room: int | None = Query(None), after: int = Query(0),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return _UNAUTHORIZED
    has_more = False
    try:
        if after:
            messages = list_messages(session, account_id=account.id, room_id=_room_param(room), after_id=after)
        else:      # 刚打开：只给最新一页，更早的按需点「加载更早的」
            messages, has_more = list_recent(session, account_id=account.id, room_id=_room_param(room),
                                             limit=PAGE_SIZE)
    except RoomNotFound:
        return JSONResponse({"detail": "会话不存在"}, status_code=404)
    return {"messages": [_message_json(m) for m in messages], "has_more": has_more,
            "rooms": _rooms_json(session, account.id, _room_param(room)),
            "latest": _latest_json(session, account.id)}


@router.get("/ai/history")
def ai_control_history(
    before: int = Query(...), room: int | None = Query(None),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    """比 `before` 更早的一页消息（点「加载更早的」）。"""
    if account is None:
        return _UNAUTHORIZED
    try:
        messages, has_more = list_recent(session, account_id=account.id, room_id=_room_param(room),
                                         before_id=before, limit=PAGE_SIZE)
    except RoomNotFound:
        return JSONResponse({"detail": "会话不存在"}, status_code=404)
    return {"messages": [_message_json(m) for m in messages], "has_more": has_more}


def _embed_url(session, account_id: int, chat_thread_id: int) -> str | None:
    """文献库里这场聊天的嵌入版地址。聊天会话/论文已删、或账号已经不在那个库里 → `None`。"""
    bind_library_of_thread(session, account_id, chat_thread_id)
    try:
        thread = get_thread(session, chat_thread_id, account_id=account_id)
        work = get_work(session, thread.work_id)
        resolve_scope(session, account_id=account_id, library_id=work.library_id)
        library_url = library_path(get_library(session, work.library_id))
    except (ChatThreadNotFound, WorkNotFound, LibraryNotFound):
        return None
    return f"{library_url}works/{work.id}/chat?thread_id={thread.id}&embed=1"


@router.get("/ai/rooms/{room_id}/paper")
def ai_control_room_paper(
    room_id: int, account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    """聊文献的会话要嵌哪个页面；`embed_url` 为 `None` 就按普通会话显示。"""
    if account is None:
        return _UNAUTHORIZED
    try:
        room = get_room(session, account_id=account.id, room_id=room_id)
    except RoomNotFound:
        return JSONResponse({"detail": "会话不存在"}, status_code=404)
    if room.chat_thread_id is None:
        return {"embed_url": None}
    return {"embed_url": _embed_url(session, account.id, room.chat_thread_id)}


def _segment_json(s: SegmentDTO) -> dict:
    return {"id": s.id, "date": local_time(s.started_at), "title": s.title, "summary": s.summary,
            "tags": s.tags}


@router.get("/ai/segments")
def ai_control_segments(
    q: str = Query("", max_length=200), offset: int = Query(0, ge=0),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    """命令对话的目录，最新的在前；`q` 同时搜卡片和段内原文。"""
    if account is None:
        return _UNAUTHORIZED
    sync_segments(session, account_id=account.id)     # 切段是惰性的：读目录前补齐
    session.commit()
    segments, total = list_segments(session, account_id=account.id, query=q.strip() or None,
                                    limit=SEGMENT_PAGE_SIZE, offset=offset)
    return {"segments": [_segment_json(s) for s in segments],
            "has_more": offset + len(segments) < total}


@router.get("/ai/segments/{segment_id}")
def ai_control_segment(
    segment_id: int, account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    """目录里某一段的原文（只读）。"""
    if account is None:
        return _UNAUTHORIZED
    try:
        segment = get_segment(session, account_id=account.id, segment_id=segment_id)
        messages = segment_messages(session, account_id=account.id, segment_id=segment_id)
    except SegmentNotFound:
        return JSONResponse({"detail": "这一段不存在"}, status_code=404)
    return {"segment": _segment_json(segment), "messages": [_message_json(m) for m in messages]}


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
            if room_id in rooms and rooms[room_id].status == "archived":
                return JSONResponse({"detail": "这个会话已关闭，先点「重新打开」"}, status_code=409)
        message = post_user_text(session, account_id=account.id, room_id=room_id, text=text,
                                 mirror=_mirror(session, account.id))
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
                         data=data, message_id=message_id, mirror=_mirror(session, account.id))
    except RoomNotFound as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    session.commit()
    return {"ok": True}


@router.get("/ai/rooms/search")
def ai_control_search_rooms(
    q: str = Query("", max_length=200),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    """按标题和聊天内容找会话，含已关闭的（侧栏顶部的搜索框）。"""
    if account is None:
        return _UNAUTHORIZED
    q = q.strip()
    return {"rooms": [_room_json(r) for r in search_rooms(session, account_id=account.id, query=q)]
            if q else []}


@router.post("/ai/rooms/{room_id}/archive")
def ai_control_archive_room(
    room_id: int, account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    """关闭 = 从列表收起，记录全部保留，可搜到、可重新打开。删除另走 `/delete`。"""
    if account is None:
        return _UNAUTHORIZED
    try:
        room = get_room(session, account_id=account.id, room_id=room_id)
    except RoomNotFound:
        return JSONResponse({"detail": "会话不存在"}, status_code=404)
    try:      # Telegram 里的话题一起删掉（内容留在这边，重新打开时再建）；删不掉就先不关，让用户能重试。
        if _mirror(session, account.id):      # 没连 Telegram（命令机器人没开）就不碰话题
            release_topic(session, account.id, room)
    except Exception as exc:  # noqa: BLE001 — 没权限/目的地没了等；原话给用户看
        return JSONResponse({"detail": f"Telegram 里的话题没删掉：{exc}。会话先保持打开，处理后再关闭。"},
                            status_code=502)
    archive_room(session, account_id=account.id, room_id=room_id)
    session.commit()
    return {"ok": True}


@router.post("/ai/rooms/{room_id}/reopen")
def ai_control_reopen_room(
    room_id: int, account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return _UNAUTHORIZED
    try:
        reopen_room(session, account_id=account.id, room_id=room_id)
        if _mirror(session, account.id):      # 开着 Telegram：话题在关闭时删了，现在重新建一个
            restore_topic(session, account.id, get_room(session, account_id=account.id, room_id=room_id))
    except RoomNotFound:
        return JSONResponse({"detail": "会话不存在"}, status_code=404)
    session.commit()
    return {"ok": True}


@router.post("/ai/rooms/{room_id}/delete")
def ai_control_delete_room(
    room_id: int, account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return _UNAUTHORIZED
    try:
        room = get_room(session, account_id=account.id, room_id=room_id)
    except RoomNotFound:
        return JSONResponse({"detail": "会话不存在"}, status_code=404)
    # 同一份对话的另一个窗口：Telegram 里的话题也一起删（失败就保留会话，让用户能重试）。
    # 绑了「聊文献」会话的，聊天记录本身也只有这一份，一起删。
    try:
        if room.chat_thread_id is not None:
            drop_room_for_thread(session, account.id, room.chat_thread_id)
            bind_library_of_thread(session, account.id, room.chat_thread_id)
            try:
                delete_thread(session, room.chat_thread_id, account_id=account.id)
            except ChatThreadNotFound:
                pass
            session.commit()
            return {"ok": True}
        if room.telegram_thread_id is not None and room.telegram_destination_id is not None:
            delete_topic_for_destination(
                session, account_id=account.id, destination_id=room.telegram_destination_id,
                thread_id=room.telegram_thread_id)
    except Exception as exc:  # noqa: BLE001 — 没权限/目的地没了等；原话给用户看
        return JSONResponse({"detail": f"Telegram 里的话题没删掉：{exc}。会话先保留，处理后再删。"},
                            status_code=502)
    delete_room(session, account_id=account.id, room_id=room_id)
    session.commit()
    return {"ok": True}
