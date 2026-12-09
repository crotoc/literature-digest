"""网盘备份的「存储目标」：账号自己的 WebDAV 位置，加上往那里备份什么、多久一次、留几份。

存成 `connections` 里 `kind=storage_target` 的一行（地址等在 config），网盘密码和备份口令一起
加密放在它的密钥里；定时放 `domain/schedules`（`target_kind="backup"`）。真正传文件在
`app/shell/backups.py`。

**每个目标一个固定的备份口令**：服务器没了，本机的备份记录也就没了，如果每次备份随机生成口令，
网盘里那些文件就打不开了。所以口令在建目标时定下（自己填，或系统生成后只显示这一次），
让用户另存到密码管理器。

只开放 WebDAV：`adapters/remote/local` 能写服务器上任意目录，不能交给账号去配。
"""

from __future__ import annotations

import io
import json
import secrets
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from caps.httpfetch import HttpFetchError, check_url_safety
from caps.remotestore import RemoteStore, RemoteStoreError, validate_path
from caps.sealedstream import SealedStreamError, check_passphrase
from domain.connections import (
    ConnectionDTO,
    ConnectionNotFound,
    create_connection,
    delete_connection,
    get_connection,
    get_decrypted_secret,
    list_connections,
    record_check_result,
    rotate_secret,
    update_connection,
)
from domain.schedules import delete_schedule, get_schedule, upsert_schedule
from infra.config import settings

KIND = "storage_target"
SCHEDULE_KIND = "backup"
SYNC_SCHEDULE_KIND = "attachment_sync"
SYNC_CRON = "*/10 * * * *"
DEFAULT_FOLDER = "ScholarMind"
DEFAULT_KEEP = 7
MAX_KEEP = 100
FREQUENCIES = {"": "不定时（只手动）", "daily": "每天", "weekly": "每周一"}
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"      # 去掉 0/O/1/I，抄写不易错


class StorageError(Exception):
    """存储目标出错，消息给人看（不含密码和口令）。"""


@dataclass(frozen=True)
class Target:
    id: int
    name: str
    url: str
    username: str
    folder: str
    tiers: list[str]
    include_secrets: bool
    keep: int
    frequency: str                    # "" | daily | weekly
    hour: int                         # UTC
    last_ok: bool | None
    last_message: str | None
    last_at: datetime | None
    attachments: bool = False         # 账号的附件存到这里（最多一个目标）
    attachment_folder: str = ""       # 附件放的文件夹，和备份文件夹各是各的
    attachment_from: str = ""         # 附件文件夹改过、旧位置的文件还没搬时，旧位置在哪
    attachment_evict: bool = False    # 附件传到网盘、核对过之后，服务器上只留一个有上限的缓存
    attachment_cache_mb: int = 1024   # 缓存上限（MB）；0 表示一传好就删


def generate_passphrase() -> str:
    """6 组 4 个字符（约 120 位），形如 `K7QD-M2WX-…`：读写不易错，也足够强。"""
    return "-".join("".join(secrets.choice(_ALPHABET) for _ in range(4)) for _ in range(6))


def open_store(url: str, username: str, password: str) -> RemoteStore:
    """按地址连上网盘。默认拒绝内网地址，免得账号借它去访问服务器内部的服务。"""
    if not settings().storage_allow_private_hosts:
        try:
            check_url_safety(url)
        except HttpFetchError as exc:
            raise StorageError(
                f"这个地址不能用：{exc}。"
                "如果网盘服务就部署在内网，请管理员设置 STORAGE_ALLOW_PRIVATE_HOSTS=true") from exc
    from adapters.remote.webdav import WebDavStore  # 延迟 import：适配器可整个拿掉
    try:
        return WebDavStore(url, username, password)
    except RemoteStoreError as exc:
        raise StorageError(str(exc)) from exc


def probe(store: RemoteStore, folder: str) -> None:
    """真写一个小文件再删掉：文件夹不存在会顺手建出来，只读账号在这里就会暴露。"""
    path = f"{folder}/.scholarmind-probe-{secrets.token_hex(4)}"
    try:
        store.check()
        store.put(path, io.BytesIO(b"ok"))
        store.delete(path)
    except RemoteStoreError as exc:
        raise StorageError(str(exc)) from exc


def _clean_folder(folder: str) -> str:
    cleaned = folder.strip().strip("/") or DEFAULT_FOLDER
    try:
        return validate_path(cleaned)
    except RemoteStoreError as exc:
        raise StorageError(str(exc)) from exc


def check_contents(tiers: set[str]) -> None:
    if not tiers or tiers - {"settings", "library", "files"}:
        raise StorageError("备份内容至少要选一项")
    if "files" in tiers and "library" not in tiers:
        raise StorageError("备份文献文件要同时备份文献库数据")


def _check_choices(tiers: set[str], keep: int, frequency: str, hour: int) -> None:
    check_contents(tiers)
    if not 1 <= keep <= MAX_KEEP:
        raise StorageError(f"保留份数要在 1 到 {MAX_KEEP} 之间")
    if frequency not in FREQUENCIES:
        raise StorageError("不认识的备份频率")
    if not 0 <= hour <= 23:
        raise StorageError("时间要在 0 到 23 点之间")


def _checked_passphrase(passphrase: str) -> str:
    try:
        check_passphrase(passphrase)
    except SealedStreamError as exc:
        raise StorageError(str(exc)) from exc
    return passphrase


def _set_schedule(db: Session, account_id: int, target_id: int, frequency: str, hour: int) -> None:
    if not frequency:
        delete_schedule(db, target_kind=SCHEDULE_KIND, target_id=target_id)
        return
    # caps/schedule 的星期字段 0 = 周一
    cron = f"0 {hour} * * *" if frequency == "daily" else f"0 {hour} * * 0"
    upsert_schedule(db, account_id=account_id, target_kind=SCHEDULE_KIND, target_id=target_id,
                    cron=cron, enabled=True)


DEFAULT_CACHE_MB = 1024


def attachment_root(config: dict) -> str:
    """附件文件夹。没单独设过的沿用旧规则：备份文件夹下的 `files`（早期传上去的文件就在那里）。"""
    return config.get("attachment_folder") or f"{config.get('folder', DEFAULT_FOLDER)}/files"


def _target(db: Session, row: ConnectionDTO) -> Target:
    config = row.config or {}
    schedule = get_schedule(db, target_kind=SCHEDULE_KIND, target_id=row.id)
    frequency, hour = "", 3
    if schedule is not None and schedule.enabled:
        fields = schedule.cron.split()
        frequency, hour = ("daily" if fields[4] == "*" else "weekly"), int(fields[1])
    return Target(
        row.id, row.name, config.get("url", ""), config.get("username", ""), config.get("folder", DEFAULT_FOLDER),
        list(config.get("tiers") or ["settings", "library"]), bool(config.get("include_secrets")),
        int(config.get("keep") or DEFAULT_KEEP), frequency, hour,
        row.last_check_ok, row.last_check_message, row.last_checked_at, bool(config.get("attachments")),
        attachment_root(config), str(config.get("attachment_from") or ""), bool(config.get("attachment_evict")),
        int(config.get("attachment_cache_mb", DEFAULT_CACHE_MB)))


def _own(db: Session, account_id: int, target_id: int) -> ConnectionDTO:
    try:
        row = get_connection(db, target_id)
    except ConnectionNotFound:
        row = None
    if row is None or row.account_id != account_id or row.kind != KIND:
        raise StorageError("找不到这个存储目标")
    return row


def list_targets(db: Session, account_id: int) -> list[Target]:
    return [_target(db, row) for row in list_connections(db, account_id=account_id, kind=KIND)]


def get_target(db: Session, account_id: int, target_id: int) -> Target:
    return _target(db, _own(db, account_id, target_id))


def find_target(db: Session, account_id: int, name: str) -> Target:
    for target in list_targets(db, account_id):
        if target.name == name.strip():
            return target
    raise StorageError(f"没有叫「{name}」的存储目标")


def attachment_target(db: Session, account_id: int) -> Target | None:
    return next((t for t in list_targets(db, account_id) if t.attachments), None)


def set_attachments(db: Session, account_id: int, target_id: int, on: bool) -> Target:
    """开/关「附件存到这个网盘」。一个账号只能有一个；关掉不动已经传上去的文件和指针。"""
    _own(db, account_id, target_id)
    for row in list_connections(db, account_id=account_id, kind=KIND):
        wanted = on and row.id == target_id
        if bool((row.config or {}).get("attachments")) == wanted or (not on and row.id != target_id):
            continue
        update_connection(db, row.id, config={**row.config, "attachments": wanted})
        if wanted:
            upsert_schedule(db, account_id=account_id, target_kind=SYNC_SCHEDULE_KIND, target_id=row.id,
                            cron=SYNC_CRON, enabled=True)
        else:
            delete_schedule(db, target_kind=SYNC_SCHEDULE_KIND, target_id=row.id)
    return get_target(db, account_id, target_id)


def set_attachment_evict(db: Session, account_id: int, target_id: int, on: bool, cache_mb: int | None = None) -> Target:
    """开/关「附件传上网盘后，服务器只留有上限的缓存」，并设缓存上限。只改设置，不立刻删任何东西。"""
    row = _own(db, account_id, target_id)
    if cache_mb is not None and cache_mb < 0:
        raise StorageError("缓存上限不能是负数")
    config = {**row.config, "attachment_evict": bool(on)}
    if cache_mb is not None:
        config["attachment_cache_mb"] = int(cache_mb)
    update_connection(db, target_id, config=config)
    return get_target(db, account_id, target_id)


def finish_attachment_move(db: Session, account_id: int, target_id: int) -> None:
    """附件都搬到新文件夹了：不再记旧位置。"""
    row = _own(db, account_id, target_id)
    update_connection(db, target_id, config={**row.config, "attachment_from": ""})


def credentials(db: Session, account_id: int, target_id: int, *, secret_key: str) -> tuple[str, str]:
    """(网盘密码, 备份口令)。"""
    _own(db, account_id, target_id)
    raw = get_decrypted_secret(db, target_id, secret_key=secret_key)
    data = json.loads(raw) if raw else {}
    return data.get("password", ""), data.get("passphrase", "")


def store_for(db: Session, account_id: int, target_id: int, *, secret_key: str) -> RemoteStore:
    row = _own(db, account_id, target_id)
    password, _passphrase = credentials(db, account_id, target_id, secret_key=secret_key)
    return open_store(row.config.get("url", ""), row.config.get("username", ""), password)


def create_target(
    db: Session, account_id: int, *, name: str, url: str, username: str, password: str, folder: str,
    tiers: set[str], include_secrets: bool, keep: int, frequency: str, hour: int, passphrase: str,
    secret_key: str, attachment_folder: str = "",
) -> tuple[Target, str | None]:
    """连得上、写得进才保存。返回 (目标, 系统生成的口令——只此一次；自带口令时为 None)。"""
    name, url, username = name.strip(), url.strip(), username.strip()
    if not name:
        raise StorageError("给这个存储目标起个名字")
    if any(t.name == name for t in list_targets(db, account_id)):
        raise StorageError(f"已经有叫「{name}」的存储目标了")
    folder = _clean_folder(folder)
    files_folder = _clean_folder(attachment_folder) if attachment_folder.strip() else f"{folder}/files"
    _check_choices(tiers, keep, frequency, hour)
    generated = None if passphrase.strip() else generate_passphrase()
    secret = _checked_passphrase(passphrase.strip() or generated)
    store = open_store(url, username, password)
    probe(store, folder)
    if files_folder != folder:
        probe(store, files_folder)
    row = create_connection(
        db, account_id=account_id, kind=KIND, name=name,
        config={"backend": "webdav", "url": url, "username": username, "folder": folder,
                "attachment_folder": files_folder, "tiers": sorted(tiers),
                "include_secrets": include_secrets, "keep": keep},
        secret_plain=json.dumps({"password": password, "passphrase": secret}), secret_key=secret_key)
    record_check_result(db, row.id, ok=True, message="连接正常")
    _set_schedule(db, account_id, row.id, frequency, hour)
    return get_target(db, account_id, row.id), generated


def update_target(
    db: Session, account_id: int, target_id: int, *, tiers: set[str], include_secrets: bool, keep: int,
    frequency: str, hour: int, password: str = "", passphrase: str = "", secret_key: str,
    name: str | None = None, url: str | None = None, username: str | None = None, folder: str | None = None,
    attachment_folder: str | None = None,
) -> Target:
    """改连接信息和备份内容/频率/份数；None、空密码、空口令表示不动。换口令只影响之后的备份。
    记录里存的是「文件夹/文件名」，改文件夹后旧备份仍找得到；换服务器则要旧文件也搬过去。"""
    row = _own(db, account_id, target_id)
    _check_choices(tiers, keep, frequency, hour)
    config = dict(row.config or {})
    new_name = row.name if name is None else name.strip()
    if not new_name:
        raise StorageError("给这个存储目标起个名字")
    if any(t.name == new_name and t.id != target_id for t in list_targets(db, account_id)):
        raise StorageError(f"已经有叫「{new_name}」的存储目标了")
    connection = {
        "url": config.get("url", "") if url is None else url.strip(),
        "username": config.get("username", "") if username is None else username.strip(),
        "folder": config.get("folder", DEFAULT_FOLDER) if folder is None else _clean_folder(folder),
    }
    # 换了服务器还沿用存着的密码，等于把密码发给新地址
    if urlsplit(connection["url"])[:2] != urlsplit(config.get("url", ""))[:2] and not password:
        raise StorageError("换了服务器地址，请同时重新填网盘密码")
    old_files = attachment_root(config)
    new_files = old_files if attachment_folder is None else _clean_folder(attachment_folder)
    reconnect = bool(password) or any(connection[key] != config.get(key) for key in connection)
    if reconnect or new_files != old_files:
        current = password or credentials(db, account_id, target_id, secret_key=secret_key)[0]
        store = open_store(connection["url"], connection["username"], current)
        probe(store, connection["folder"])
        if new_files != connection["folder"]:
            probe(store, new_files)
    # 附件文件夹改了：旧位置的文件等用户点「搬过去」；再改一次仍记最早那个旧位置（文件还在那里）
    pending = str(config.get("attachment_from") or "")
    if new_files != old_files:
        pending = "" if new_files == pending else (pending or old_files)
    if password or passphrase.strip():
        old_password, old_passphrase = credentials(db, account_id, target_id, secret_key=secret_key)
        new_passphrase = _checked_passphrase(passphrase.strip()) if passphrase.strip() else old_passphrase
        rotate_secret(db, target_id, secret_key=secret_key, secret_plain=json.dumps(
            {"password": password or old_password, "passphrase": new_passphrase}))
    update_connection(db, target_id, name=new_name, config={
        **config, **connection, "attachment_folder": new_files, "attachment_from": pending,
        "tiers": sorted(tiers), "include_secrets": include_secrets, "keep": keep})
    if reconnect:
        record_check_result(db, target_id, ok=True, message="连接正常")
    _set_schedule(db, account_id, target_id, frequency, hour)
    return get_target(db, account_id, target_id)


def check_target(db: Session, account_id: int, target_id: int, *, secret_key: str) -> tuple[bool, str]:
    target = get_target(db, account_id, target_id)
    try:
        probe(store_for(db, account_id, target_id, secret_key=secret_key), target.folder)
        ok, message = True, "连接正常"
    except StorageError as exc:
        ok, message = False, str(exc)
    record_check_result(db, target_id, ok=ok, message=message)
    return ok, message


def note_result(db: Session, target_id: int, *, ok: bool, message: str) -> None:
    record_check_result(db, target_id, ok=ok, message=message)


def remove_target(db: Session, account_id: int, target_id: int) -> None:
    """删配置和定时；网盘上已经备份的文件不动。"""
    _own(db, account_id, target_id)
    delete_schedule(db, target_kind=SCHEDULE_KIND, target_id=target_id)
    delete_schedule(db, target_kind=SYNC_SCHEDULE_KIND, target_id=target_id)
    delete_connection(db, target_id)
