"""设置页的「网盘」tab（`/drives`）。不进顶部导航；外框和左菜单用 `app/shell/settings_tabs`。"""

from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.shell import attachment_sync, backups, storage_targets
from app.shell.deps import current_account, db
from app.shell.settings_tabs import menu_context
from app.shell.templating import templates
from app.worker.attachment_job import (
    JOB_KIND_ATTACHMENT_CHECK,
    JOB_KIND_ATTACHMENT_MIGRATE,
    JOB_KIND_ATTACHMENT_MOVE,
    JOB_KIND_ATTACHMENT_SYNC,
    JOB_KIND_ATTACHMENT_TIDY,
    enqueue_attachment_check,
    enqueue_attachment_migrate,
    enqueue_attachment_move,
    enqueue_attachment_sync,
    enqueue_attachment_tidy,
    request_cancel_migrate,
)
from domain.accounts import AccountDTO
from domain.jobs import list_jobs
from infra.config import settings

router = APIRouter()
nav = None  # 设置页里的一个 tab，不单独进导航

DEFAULT_BACKUP_FOLDER = f"{storage_targets.DEFAULT_FOLDER}/backup"
DEFAULT_FILES_FOLDER = f"{storage_targets.DEFAULT_FOLDER}/files"


def _key() -> str:
    return backups.default_paths().secret_key


def _job_state(session, account: AccountDTO, kind: str, extra=()) -> dict:
    jobs = list_jobs(session, account_id=account.id, kind=kind)
    last = max(jobs, key=lambda j: j.id, default=None)
    counts = (last.counts or {}) if last else {}
    return {"running": bool(last and last.status in ("queued", "running")), "error": counts.get("error", ""),
            "missing": counts.get("missing", 0), "changed": counts.get("changed", 0),
            "conflict": counts.get("conflict", 0), **{key: counts.get(key, 0) for key in extra}}


def _attachment_status(session, account: AccountDTO) -> dict | None:
    """存附件的那个网盘：传到哪了、有没有在搬。没指定就 None。"""
    target = storage_targets.attachment_target(session, account.id)
    if target is None:
        return None
    done, total = attachment_sync.status(session, account.id)
    sync = _job_state(session, account, JOB_KIND_ATTACHMENT_SYNC)
    move = _job_state(session, account, JOB_KIND_ATTACHMENT_MOVE)
    tidy = _job_state(session, account, JOB_KIND_ATTACHMENT_TIDY)
    migrate = _job_state(session, account, JOB_KIND_ATTACHMENT_MIGRATE, extra=("done",))
    check = _job_state(session, account, JOB_KIND_ATTACHMENT_CHECK, extra=("refound", "lost", "accepted"))
    return {"done": done, "total": total, "running": sync["running"], "error": sync["error"],
            "missing": sync["missing"], "changed": sync["changed"],
            "checking": check["running"], "check_error": check["error"], "check_changed": check["changed"],
            "check_refound": check["refound"], "check_lost": check["lost"], "check_missing": check["missing"],
            "check_accepted": check["accepted"],
            "migrating": migrate["running"], "migrate_done": migrate["done"],
            "migrate_error": migrate["error"], "migrate_conflict": migrate["conflict"],
            "tidying": tidy["running"], "tidy_error": tidy["error"], "tidy_missing": tidy["missing"],
            "moving": move["running"], "move_error": move["error"], "move_conflict": move["conflict"]}


def _is_busy(status: dict | None) -> bool:
    """有后台任务在跑：页面要自动刷新，才看得到进度。"""
    return bool(status and any(status[key] for key in ("running", "migrating", "tidying", "moving", "checking")))


def _render(request: Request, session, account: AccountDTO, **extra) -> HTMLResponse:
    attachment_status = _attachment_status(session, account)
    targets = storage_targets.list_targets(session, account.id)
    pending = {t.id: storage_targets.onedrive_pending(session, account.id, t.id, secret_key=_key())
               for t in targets if t.backend == storage_targets.BACKEND_ONEDRIVE}
    context = {
        **menu_context("drives"),
        "redirect_ok": _redirect_uri(request) is not None,
        "targets": targets, "pending": pending, "onedrive_default": bool(settings().onedrive_client_id),
        "google_default": storage_targets.google_configured(),
        "attachment_status": attachment_status, "busy": _is_busy(attachment_status),
        "attach_target": next((t for t in targets if t.attachments), None),
        "attach_choices": [t for t in targets if t.connected and not t.attachments],
        "default_backup_folder": DEFAULT_BACKUP_FOLDER, "default_files_folder": DEFAULT_FILES_FOLDER,
        "new_target": None, "message": None, "error": None, "feedback": None,
    }
    context.update(extra)
    return templates.TemplateResponse(request, "drives/index.html", context)


def _say(slot: str | None, kind: str, text: str) -> dict:
    """操作结果：有槽名就放进那个功能区（`feedback`），没有才用页面顶部的老位置（`message`/`error`）。"""
    if slot:
        return {"feedback": {"slot": slot, "kind": kind, "text": text}}
    return {("error" if kind == "danger" else "message"): text}


def _act(request: Request, session, account: AccountDTO, action, slot: str | None = None) -> HTMLResponse:
    """跑一个操作；`action` 返回给页面的附加内容。出错回滚并显示原因。`slot`：结果显示在页面上哪个功能区
    （见 shell 的 `_feedback.html`）。"""
    try:
        extra = action()
    except storage_targets.StorageError as exc:
        session.rollback()
        return _render(request, session, account, **_say(slot, "danger", str(exc)))
    session.commit()
    extra = dict(extra)
    for key, kind in (("message", "info"), ("error", "danger")):
        if key in extra:
            extra.update(_say(slot, kind, extra.pop(key)))
    return _render(request, session, account, **extra)


@router.get("/drives", response_class=HTMLResponse)
def drives_page(
    request: Request, connected: int = 0,
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    if connected:                              # 跳转登录成功后回到这里，地址栏里就不留一次性的授权码了
        try:
            target = storage_targets.get_target(session, account.id, connected)
        except storage_targets.StorageError:
            target = None
        if target is not None and target.connected:
            return _render(request, session, account, **_say(f"drive-{target.id}", "info",
                                                             f"「{target.name}」已连接 {target.label}。"))
    return _render(request, session, account)


@router.post("/drives", response_class=HTMLResponse)
def add_drive_route(
    request: Request, name: str = Form(""), url: str = Form(""), username: str = Form(""),
    password: str = Form(""), folder: str = Form(DEFAULT_BACKUP_FOLDER),
    attachment_folder: str = Form(DEFAULT_FILES_FOLDER), passphrase: str = Form(""),
    backend: str = Form("webdav"), client_id: str = Form(""),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def add_onedrive():
        target, generated = storage_targets.create_onedrive_target(
            session, account.id, name=name, client_id=client_id, folder=folder,
            attachment_folder=attachment_folder, passphrase=passphrase, secret_key=_key())
        return {"new_target": {"name": target.name, "passphrase": generated},
                "message": f"已保存「{target.name}」。下一步：点它右上角的「连接 OneDrive」，在微软页面上登录一次。"}

    def add_gdrive():
        target, generated = storage_targets.create_gdrive_target(
            session, account.id, name=name, folder=folder, attachment_folder=attachment_folder,
            passphrase=passphrase, secret_key=_key())
        return {"new_target": {"name": target.name, "passphrase": generated},
                "message": f"已保存「{target.name}」。下一步：点它右上角的「连接 Google Drive」，"
                           "在 Google 页面上登录并同意。"}

    def add():
        target, generated = storage_targets.create_target(
            session, account.id, name=name, url=url, username=username, password=password, folder=folder,
            attachment_folder=attachment_folder, passphrase=passphrase, secret_key=_key())
        return {"new_target": {"name": target.name, "passphrase": generated},
                "message": f"已连接「{target.name}」。备份内容和频率到「备份与迁移」里设置。"}

    chosen = {"onedrive": add_onedrive, "gdrive": add_gdrive}.get(backend, add)
    return _act(request, session, account, chosen, slot="add")


@router.post("/drives/{target_id}/update", response_class=HTMLResponse)
def update_drive_route(
    request: Request, target_id: int, name: str = Form(""), url: str = Form(""), username: str = Form(""),
    password: str = Form(""), folder: str = Form(""), attachment_folder: str = Form(""),
    client_id: str = Form(""),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def update():
        current = storage_targets.get_target(session, account.id, target_id)
        if current.is_oauth:
            target = storage_targets.update_onedrive_target(
                session, account.id, target_id, name=name, folder=folder, attachment_folder=attachment_folder,
                client_id=client_id or None)
            note = "" if target.connected else "应用 ID 改了，请重新点「连接 OneDrive」。"
            if target.attachments and target.attachment_from:
                note += "附件文件夹改了，旧位置的文件还没动，点下面的「搬到新位置」。"
            return {"message": f"「{target.name}」的设置已保存。{note}"}
        target = storage_targets.update_target(
            session, account.id, target_id, password=password, secret_key=_key(), name=name, url=url,
            username=username, folder=folder,
            attachment_folder=attachment_folder)
        note = ""
        if target.attachments and target.attachment_from:
            note = "附件文件夹改了，旧位置的文件还没动，点下面的「搬到新位置」。"
        return {"message": f"「{target.name}」的设置已保存。{note}"}

    return _act(request, session, account, update, slot=f"drive-{target_id}")


@router.post("/drives/{target_id}/onedrive/start", response_class=HTMLResponse)
def onedrive_start_route(
    request: Request, target_id: int,
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def start():
        storage_targets.onedrive_start(session, account.id, target_id, secret_key=_key())
        return {"message": "已向微软要到登录码，按下面的步骤完成授权。"}

    return _act(request, session, account, start, slot=f"drive-{target_id}")


def _redirect_uri(request: Request) -> str | None:
    """跳转登录用的回调地址；条件不满足返回 None（页面就只给验证码方式）。
    要求：配了 https 的对外网址，而且这次就是从这个网址打开的页面
    （否则微软跳回来时，浏览器里没有这个网站的登录状态）。"""
    base = (settings().public_base_url or "").rstrip("/")
    if not base.startswith("https://") or urlsplit(base).netloc != request.headers.get("host", ""):
        return None
    return base + storage_targets.CALLBACK_PATH


@router.post("/drives/{target_id}/oauth/redirect")
def oauth_redirect_route(
    request: Request, target_id: int,
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    """跳转登录：存好一次性校验值，把浏览器送去微软登录页。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    uri = _redirect_uri(request)
    try:
        if uri is None:
            raise storage_targets.StorageError("这个地址不能用跳转登录，请用验证码方式连接")
        url = storage_targets.oauth_redirect_start(session, account.id, target_id, uri, secret_key=_key())
    except storage_targets.StorageError as exc:
        session.rollback()
        return _render(request, session, account, **_say(f"drive-{target_id}", "danger", str(exc)))
    session.commit()
    return RedirectResponse(url, status_code=303)


@router.get("/drives/onedrive/callback", response_class=HTMLResponse)
def onedrive_callback_route(
    request: Request, code: str = "", state: str = "", error: str = "", error_description: str = "",
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    """微软登录完跳回来的地方。成功回到网盘页；失败（含你在微软页面上点了拒绝）显示原因。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    if error:
        reason = ("你在微软页面上拒绝了授权" if error == "access_denied"
                  else f"微软返回了错误（{error}）{error_description[:150]}")
        return _render(request, session, account, **_say("add", "danger", reason))
    try:
        target = storage_targets.oauth_redirect_finish(
            session, account.id, state=state, code=code, secret_key=_key())
    except storage_targets.StorageError as exc:
        session.commit()                       # 用过的 state 已作废，要存下来
        return _render(request, session, account, **_say("add", "danger", str(exc)))
    session.commit()
    return RedirectResponse(f"/drives?connected={target.id}", status_code=303)


@router.post("/drives/{target_id}/onedrive/poll")
def onedrive_poll_route(
    target_id: int, account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    """页面每隔几秒问一次：用户在微软页面上点完了没有。"""
    if account is None:
        return JSONResponse({"status": "error", "message": "登录已过期，请刷新页面"}, status_code=401)
    try:
        status = storage_targets.onedrive_poll(session, account.id, target_id, secret_key=_key())
    except storage_targets.StorageError as exc:
        session.commit()                     # 码过期/被拒绝时已清掉待授权状态
        return JSONResponse({"status": "error", "message": str(exc)})
    session.commit()
    return JSONResponse({"status": status})


@router.post("/drives/{target_id}/test", response_class=HTMLResponse)
def test_drive_route(
    request: Request, target_id: int,
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def test():
        ok, message = storage_targets.check_target(session, account.id, target_id, secret_key=_key())
        return {"message": message} if ok else {"error": message}

    return _act(request, session, account, test, slot=f"drive-{target_id}")


@router.post("/drives/{target_id}/attachments", response_class=HTMLResponse)
def attachments_drive_route(
    request: Request, target_id: int, on: str = Form(""),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def toggle():
        current = storage_targets.attachment_target(session, account.id)
        if on and current is not None and current.id == target_id:     # 已经是默认：这是「立即核对并补传」
            enqueue_attachment_sync(session, account_id=account.id, verify=True)
            return {"message": f"已开始核对「{current.name}」上的附件并补传缺的。"}
        if on:
            return _make_default(session, account, target_id)
        storage_targets.set_attachments(session, account.id, target_id, False)
        return {"message": "已停止往网盘传附件。已经传上去的文件不动。"}

    return _act(request, session, account, toggle, slot="attachments")


def _make_default(session, account: AccountDTO, target_id: int) -> dict:
    """把这个网盘设为附件的默认存储。已有附件在别的网盘上时**必须迁移**（复制完全部成功才切换）：
    只改「存哪里」不搬文件，旧附件的位置在新网盘上就不存在了，服务器副本一被清掉就取不回来。"""
    target = storage_targets.get_target(session, account.id, target_id)
    if not target.connected:
        raise storage_targets.StorageError("这个网盘还没有连接，先点「连接 OneDrive」")
    current = storage_targets.attachment_target(session, account.id)
    if current is not None and current.id == target.id:
        return {"message": "它已经是默认附件存储了。"}
    on_drive, _total = attachment_sync.status(session, account.id)
    if current is not None and on_drive > 0:
        enqueue_attachment_migrate(session, account_id=account.id, dest_id=target.id)
        return {"message": f"已开始把 {on_drive} 个附件从「{current.name}」迁到「{target.name}」，全部成功后"
                           "自动切换为默认。旧网盘上的文件不会删。"}
    storage_targets.set_attachments(session, account.id, target.id, True)
    enqueue_attachment_sync(session, account_id=account.id, verify=True)
    return {"message": f"「{target.name}」已设为默认附件存储，已开始把附件传上去。服务器上的副本暂时保留。"}


@router.post("/drives/attachments/default", response_class=HTMLResponse)
def default_attachments_route(
    request: Request, target_id: str = Form(""),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def choose():
        if not target_id.strip().isdigit():
            raise storage_targets.StorageError("先选一个网盘")
        return _make_default(session, account, int(target_id))

    return _act(request, session, account, choose, slot="attachments")


@router.post("/drives/migrate/cancel", response_class=HTMLResponse)
def cancel_migrate_route(
    request: Request, account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def cancel():
        if not request_cancel_migrate(session, account_id=account.id):
            raise storage_targets.StorageError("现在没有在跑的迁移")
        return {"message": "已请求取消，几秒内会停下。已复制的文件留在新网盘上，附件仍存在原网盘，没有切换。"}

    return _act(request, session, account, cancel, slot="attachments")


@router.post("/drives/{target_id}/evict", response_class=HTMLResponse)
def evict_drive_route(
    request: Request, target_id: int, on: str = Form(""), cache_mb: str = Form(""),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def toggle():
        if cache_mb.strip() and not cache_mb.strip().isdigit():
            raise storage_targets.StorageError("缓存上限要填一个整数（MB）")
        storage_targets.set_attachment_evict(
            session, account.id, target_id, bool(on), int(cache_mb) if cache_mb.strip() else None)
        if not on:
            return {"message": "已关闭。之后传上去的附件会继续留在服务器上；已经删掉的副本打开时会从网盘取回。"}
        enqueue_attachment_sync(session, account_id=account.id)
        return {"message": "已保存。稍后后台会把超出缓存上限的、已经安全传到网盘的附件副本删掉。"}

    return _act(request, session, account, toggle, slot="attachments")


@router.post("/drives/{target_id}/check", response_class=HTMLResponse)
def check_attachments_route(
    request: Request, target_id: int, accept: str = Form(""),
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def check():
        target = storage_targets.get_target(session, account.id, target_id)
        if not target.attachments:
            raise storage_targets.StorageError("附件没有存在这个网盘上")
        enqueue_attachment_check(session, account_id=account.id, accept_changed=bool(accept))
        if accept:
            return {"message": "已开始接受网盘上被改过的新版本（只更新记录，不会写回网盘）。"}
        return {"message": "已开始核对：文件被挪走或改过名的会按内容找回，被改过内容的会列出来等你决定。"}

    return _act(request, session, account, check, slot="attachments")


@router.post("/drives/{target_id}/migrate", response_class=HTMLResponse)
def migrate_attachments_route(
    request: Request, target_id: int,
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def migrate():
        target = storage_targets.get_target(session, account.id, target_id)
        current = storage_targets.attachment_target(session, account.id)
        if current is None:
            raise storage_targets.StorageError("现在没有存附件的网盘，直接点「附件存到这个网盘」就行")
        if current.id == target.id:
            raise storage_targets.StorageError("附件已经在这个网盘上了")
        enqueue_attachment_migrate(session, account_id=account.id, dest_id=target.id)
        return {"message": f"已开始把附件从「{current.name}」复制到「{target.name}」，全部成功后自动切换。"
                           "旧网盘上的文件不会删。"}

    return _act(request, session, account, migrate, slot="attachments")


@router.post("/drives/{target_id}/tidy", response_class=HTMLResponse)
def tidy_attachments_route(
    request: Request, target_id: int,
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def tidy():
        target = storage_targets.get_target(session, account.id, target_id)
        if not target.attachments:
            raise storage_targets.StorageError("附件没有存在这个网盘上")
        enqueue_attachment_tidy(session, account_id=account.id)
        return {"message": "已开始按现在的命名规则整理网盘上的文件名（网盘内部改名，不重传）。"}

    return _act(request, session, account, tidy, slot="attachments")


@router.post("/drives/{target_id}/move", response_class=HTMLResponse)
def move_attachments_route(
    request: Request, target_id: int,
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def move():
        target = storage_targets.get_target(session, account.id, target_id)
        if not (target.attachments and target.attachment_from):
            raise storage_targets.StorageError("没有需要搬的附件")
        enqueue_attachment_move(session, account_id=account.id)
        return {"message": f"已开始把附件从 {target.attachment_from}/ 搬到 {target.attachment_folder}/"
                           "（在网盘内部移动，不用重新上传）。"}

    return _act(request, session, account, move, slot="attachments")


@router.post("/drives/{target_id}/delete", response_class=HTMLResponse)
def delete_drive_route(
    request: Request, target_id: int,
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    def remove():
        storage_targets.remove_target(session, account.id, target_id)
        return {"message": "已删除这个网盘的连接。网盘上的文件没有动。"}

    return _act(request, session, account, remove)
