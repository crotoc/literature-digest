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
import threading
import time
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
from domain.settings import get_account_setting, set_account_setting
from infra.config import settings

KIND = "storage_target"
BACKEND_WEBDAV = "webdav"
BACKEND_ONEDRIVE = "onedrive"
BACKEND_GDRIVE = "gdrive"
GDRIVE_LABEL = "Google Drive"
ONEDRIVE_LABEL = "OneDrive"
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
    backend: str = BACKEND_WEBDAV     # webdav | onedrive
    client_id: str = ""               # OneDrive：微软应用（客户端）ID
    connected: bool = True            # OneDrive：已经在微软页面上授权过了；WebDAV 恒为 True
    backup: bool = True               # 勾选了「备份到这里」
    own_settings: bool = False        # 备份内容/频率/份数用这个网盘自己的，不跟账号统一设置走
    backup_default: bool = False      # 是「默认备份网盘」（手动「立即备份」、默认列表用它）

    @property
    def label(self) -> str:
        return {BACKEND_ONEDRIVE: ONEDRIVE_LABEL, BACKEND_GDRIVE: GDRIVE_LABEL}.get(self.backend, "WebDAV")

    @property
    def is_oauth(self) -> bool:
        """要在微软/Google 页面上授权的网盘（不是填网址和密码的 WebDAV）。"""
        return self.backend in (BACKEND_ONEDRIVE, BACKEND_GDRIVE)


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


def _pending_old_folder(config: dict, old_files: str, new_files: str) -> str:
    """附件文件夹改了之后，旧位置里还没搬的文件在哪。**只有这个网盘此刻存着附件才有文件要搬**：
    不是默认附件存储时那里根本没有文件，记下旧位置只会留一个假的——之后改回去就被当成「已经搬回原处」，
    而文件其实在别处。再改一次仍记最早那个旧位置（文件还在那里）；改回那个位置就不用搬了。"""
    pending = str(config.get("attachment_from") or "")
    if not config.get("attachments"):
        return ""
    if new_files != old_files:
        pending = "" if new_files == pending else (pending or old_files)
    return pending


SETTINGS_MODULE, SETTINGS_KEY = "storage", "backup"
_OWN_KEYS = ("tiers", "include_secrets", "keep")


@dataclass(frozen=True)
class BackupSettings:
    """账号统一的备份设置：所有勾选了「备份到这里」的网盘共用；`default_target_id` 是默认备份网盘。"""
    tiers: list[str]
    include_secrets: bool
    keep: int
    frequency: str
    hour: int
    default_target_id: int | None


def backup_settings(db: Session, account_id: int) -> BackupSettings:
    raw = get_account_setting(db, account_id=account_id, module=SETTINGS_MODULE, key=SETTINGS_KEY)
    raw = raw if isinstance(raw, dict) else {}
    return BackupSettings(
        sorted(raw.get("tiers") or ["settings", "library"]), bool(raw.get("include_secrets", True)),
        int(raw.get("keep") or DEFAULT_KEEP), str(raw.get("frequency") or ""), int(raw.get("hour", 3)),
        raw.get("default_target_id"))


def _store_settings(db: Session, account_id: int, value: BackupSettings) -> None:
    set_account_setting(db, account_id=account_id, module=SETTINGS_MODULE, key=SETTINGS_KEY, value={
        "tiers": sorted(value.tiers), "include_secrets": value.include_secrets, "keep": value.keep,
        "frequency": value.frequency, "hour": value.hour, "default_target_id": value.default_target_id})


def _cron(frequency: str, hour: int) -> str:
    return f"0 {hour} * * *" if frequency == "daily" else f"0 {hour} * * 0"       # 星期字段 0 = 周一


def sync_backup_schedules(db: Session, account_id: int) -> None:
    """让「按统一设置走、且勾选了备份」的网盘都有（或没有）定时备份；自己单独设置的网盘不动。"""
    shared = backup_settings(db, account_id)
    for row in list_connections(db, account_id=account_id, kind=KIND):
        config = row.config or {}
        if "tiers" in config:
            continue
        if config.get("backup", True) is not False and shared.frequency:
            upsert_schedule(db, account_id=account_id, target_kind=SCHEDULE_KIND, target_id=row.id,
                            cron=_cron(shared.frequency, shared.hour), enabled=True)
        else:
            delete_schedule(db, target_kind=SCHEDULE_KIND, target_id=row.id)


def default_backup_target(db: Session, account_id: int) -> Target | None:
    """默认备份网盘：设定的那个（还在、还勾着备份）；否则第一个勾了备份的；都没有就 None。"""
    candidates = [t for t in list_targets(db, account_id) if t.backup]
    return next((t for t in candidates if t.backup_default), candidates[0] if candidates else None)


def set_backup_settings(
    db: Session, account_id: int, *, tiers: set[str], include_secrets: bool, keep: int, frequency: str,
    hour: int, default_target_id: int | None,
) -> BackupSettings:
    _check_choices(tiers, keep, frequency, hour)
    if default_target_id is not None:
        chosen = get_target(db, account_id, default_target_id)
        if not chosen.backup:
            raise StorageError(f"「{chosen.name}」没有勾选「备份到这里」，不能当默认备份网盘")
    value = BackupSettings(sorted(tiers), include_secrets, keep, frequency, hour, default_target_id)
    _store_settings(db, account_id, value)
    sync_backup_schedules(db, account_id)
    return value


def set_backup_enabled(db: Session, account_id: int, target_id: int, on: bool) -> Target:
    """勾选/取消「备份到这里」。取消只停以后的备份，不删网盘上已有的备份文件和记录。"""
    row = _own(db, account_id, target_id)
    update_connection(db, target_id, config={**row.config, "backup": bool(on)})
    if not on:
        delete_schedule(db, target_kind=SCHEDULE_KIND, target_id=target_id)
        shared = backup_settings(db, account_id)
        if shared.default_target_id == target_id:
            _store_settings(db, account_id, BackupSettings(**{**shared.__dict__, "default_target_id": None}))
    sync_backup_schedules(db, account_id)
    return get_target(db, account_id, target_id)


def use_shared_settings(db: Session, account_id: int, target_id: int) -> Target:
    """这个网盘不再单独设置，改按账号统一的设置走。"""
    row = _own(db, account_id, target_id)
    update_connection(db, target_id, config={k: v for k, v in row.config.items() if k not in _OWN_KEYS})
    delete_schedule(db, target_kind=SCHEDULE_KIND, target_id=target_id)
    sync_backup_schedules(db, account_id)
    return get_target(db, account_id, target_id)


def change_passphrase(db: Session, account_id: int, target_id: int, passphrase: str, *, secret_key: str) -> None:
    """只换备份口令（影响之后的备份）。"""
    _own(db, account_id, target_id)
    new = _checked_passphrase(passphrase.strip())
    password, _old = credentials(db, account_id, target_id, secret_key=secret_key)
    data = _secret_data(db, target_id, secret_key=secret_key)
    rotate_secret(db, target_id, secret_key=secret_key, secret_plain=json.dumps({**data, "passphrase": new}))


def _target(db: Session, row: ConnectionDTO) -> Target:
    config = row.config or {}
    own = "tiers" in config
    shared = backup_settings(db, row.account_id)
    if own:
        schedule = get_schedule(db, target_kind=SCHEDULE_KIND, target_id=row.id)
        frequency, hour = "", 3
        if schedule is not None and schedule.enabled:
            fields = schedule.cron.split()
            frequency, hour = ("daily" if fields[4] == "*" else "weekly"), int(fields[1])
        tiers, secrets_in, keep = (
            list(config.get("tiers") or shared.tiers), bool(config.get("include_secrets")),
            int(config.get("keep") or DEFAULT_KEEP))
    else:
        frequency, hour, tiers, secrets_in, keep = (
            shared.frequency, shared.hour, shared.tiers, shared.include_secrets, shared.keep)
    enabled = config.get("backup", True) is not False
    return Target(
        row.id, row.name, config.get("url") or {BACKEND_ONEDRIVE: ONEDRIVE_LABEL, BACKEND_GDRIVE: GDRIVE_LABEL}.get(
            config.get("backend"), ""),
        config.get("username", ""), config.get("folder", DEFAULT_FOLDER),
        list(tiers), secrets_in, keep, frequency, hour,
        row.last_check_ok, row.last_check_message, row.last_checked_at, bool(config.get("attachments")),
        attachment_root(config), str(config.get("attachment_from") or ""), bool(config.get("attachment_evict")),
        int(config.get("attachment_cache_mb", DEFAULT_CACHE_MB)),
        config.get("backend", BACKEND_WEBDAV), config.get("client_id", ""),
        config.get("connected", True) is not False, enabled, own,
        enabled and shared.default_target_id == row.id)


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


def effective_client_id(config: dict) -> str:
    """这个目标登录微软用哪个应用：自己填过的优先，否则用本站配置的 `ONEDRIVE_CLIENT_ID`。"""
    return str(config.get("client_id") or settings().onedrive_client_id or "")


def _secret_data(db: Session, target_id: int, *, secret_key: str) -> dict:
    raw = get_decrypted_secret(db, target_id, secret_key=secret_key)
    return json.loads(raw) if raw else {}


def _save_secret_data(db: Session, target_id: int, data: dict, *, secret_key: str) -> None:
    rotate_secret(db, target_id, secret_key=secret_key, secret_plain=json.dumps(data))


#: 测试用：不为 None 时，OneDrive 的联网（微软登录 + Graph）都走这个传输，不碰真网络
transport_override = None
_access_tokens: dict[tuple[int, int], object] = {}      # (账号, 目标) → 还没过期的 access token
_token_lock = threading.Lock()


def _onedrive_token_provider(db: Session, account_id: int, target_id: int, *, secret_key: str, transport=None):
    """给 OneDrive 适配器的令牌来源：先用缓存里没过期的；没有或被要求刷新就用刷新令牌换新的，
    **并把微软可能换发的新刷新令牌立刻存回去**（旧的过一阵就不能用了）。"""
    from adapters.remote import ms_oauth

    def provide(force: bool) -> str:
        key = (account_id, target_id)
        with _token_lock:
            cached = _access_tokens.get(key)
            if cached is not None and not force and time.time() < cached.expires_at:
                return cached.access_token
            row = _own(db, account_id, target_id)
            data = _secret_data(db, target_id, secret_key=secret_key)
            if not data.get("refresh_token"):
                raise StorageError("还没有连接 OneDrive：到「网盘」页点「连接 OneDrive」")
            try:
                tokens = ms_oauth.refresh_tokens(
                    effective_client_id(row.config), data["refresh_token"], transport=transport)
            except RemoteStoreError as exc:
                raise StorageError(str(exc)) from exc
            if tokens.refresh_token != data["refresh_token"]:
                _save_secret_data(db, target_id, {**data, "refresh_token": tokens.refresh_token}, secret_key=secret_key)
                db.commit()
            _access_tokens[key] = tokens
            return tokens.access_token

    return provide


def google_configured() -> bool:
    return bool(settings().google_client_id and settings().google_client_secret)


def _google_token_provider(db: Session, account_id: int, target_id: int, *, secret_key: str, transport=None):
    """给 Google Drive 适配器的令牌来源。Google 的刷新令牌不轮换，所以不用存新的。"""
    from adapters.remote import google_oauth

    def provide(force: bool) -> str:
        key = (account_id, target_id)
        with _token_lock:
            cached = _access_tokens.get(key)
            if cached is not None and not force and time.time() < cached.expires_at:
                return cached.access_token
            _own(db, account_id, target_id)
            data = _secret_data(db, target_id, secret_key=secret_key)
            if not data.get("refresh_token"):
                raise StorageError("还没有连接 Google Drive：到「网盘」页点「连接 Google Drive」")
            if not google_configured():
                raise StorageError("服务器没有配置 Google 应用（GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET）")
            try:
                tokens = google_oauth.refresh_tokens(
                    settings().google_client_id, settings().google_client_secret, data["refresh_token"],
                    transport=transport)
            except RemoteStoreError as exc:
                raise StorageError(str(exc)) from exc
            _access_tokens[key] = tokens
            return tokens.access_token

    return provide


def store_for(db: Session, account_id: int, target_id: int, *, secret_key: str, transport=None) -> RemoteStore:
    row = _own(db, account_id, target_id)
    transport = transport or transport_override
    if row.config.get("backend") == BACKEND_ONEDRIVE:
        if row.config.get("connected") is False:
            raise StorageError("还没有连接 OneDrive：到「网盘」页点「连接 OneDrive」")
        from adapters.remote.onedrive import OneDriveStore  # 延迟 import：适配器可整个拿掉
        return OneDriveStore(
            _onedrive_token_provider(db, account_id, target_id, secret_key=secret_key, transport=transport),
            transport=transport)
    if row.config.get("backend") == BACKEND_GDRIVE:
        if row.config.get("connected") is False:
            raise StorageError("还没有连接 Google Drive：到「网盘」页点「连接 Google Drive」")
        from adapters.remote.gdrive import GoogleDriveStore
        return GoogleDriveStore(
            _google_token_provider(db, account_id, target_id, secret_key=secret_key, transport=transport),
            transport=transport)
    password, _passphrase = credentials(db, account_id, target_id, secret_key=secret_key)
    return open_store(row.config.get("url", ""), row.config.get("username", ""), password)


def _own_config(tiers: set[str] | None, include_secrets: bool, keep: int) -> dict:
    return {} if tiers is None else {"tiers": sorted(tiers), "include_secrets": include_secrets, "keep": keep}


def create_target(
    db: Session, account_id: int, *, name: str, url: str, username: str, password: str, folder: str,
    passphrase: str, secret_key: str, attachment_folder: str = "", tiers: set[str] | None = None,
    include_secrets: bool = True, keep: int = DEFAULT_KEEP, frequency: str = "", hour: int = 3,
) -> tuple[Target, str | None]:
    """连得上、写得进才保存。返回 (目标, 系统生成的口令——只此一次；自带口令时为 None)。"""
    name, url, username = name.strip(), url.strip(), username.strip()
    if not name:
        raise StorageError("给这个存储目标起个名字")
    if any(t.name == name for t in list_targets(db, account_id)):
        raise StorageError(f"已经有叫「{name}」的存储目标了")
    folder = _clean_folder(folder)
    files_folder = _clean_folder(attachment_folder) if attachment_folder.strip() else f"{folder}/files"
    if tiers is not None:                    # 不给就按账号统一的备份设置；给了就是这个网盘单独设置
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
                "attachment_folder": files_folder, **_own_config(tiers, include_secrets, keep)},
        secret_plain=json.dumps({"password": password, "passphrase": secret}), secret_key=secret_key)
    record_check_result(db, row.id, ok=True, message="连接正常")
    if tiers is not None:
        _set_schedule(db, account_id, row.id, frequency, hour)
    else:
        sync_backup_schedules(db, account_id)
    return get_target(db, account_id, row.id), generated


def create_onedrive_target(
    db: Session, account_id: int, *, name: str, client_id: str, folder: str, passphrase: str, secret_key: str,
    attachment_folder: str = "", tiers: set[str] | None = None, include_secrets: bool = True,
    keep: int = DEFAULT_KEEP, frequency: str = "", hour: int = 3,
) -> tuple[Target, str | None]:
    """OneDrive 目标。登录要在微软页面上点同意，所以这里**不联网**：先存成「未连接」，
    再用 `onedrive_start` / `onedrive_poll` 完成授权。返回 (目标, 系统生成的口令——只此一次)。"""
    name, client_id = name.strip(), client_id.strip()
    if not name:
        raise StorageError("给这个存储目标起个名字")
    if any(t.name == name for t in list_targets(db, account_id)):
        raise StorageError(f"已经有叫「{name}」的存储目标了")
    if client_id and not _looks_like_client_id(client_id):
        raise StorageError("应用（客户端）ID 是一串 36 位的 ID，形如 xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx")
    if not client_id and not settings().onedrive_client_id:
        raise StorageError("请填微软应用（客户端）ID（管理员也可以在服务器配置 ONEDRIVE_CLIENT_ID，大家就不用填了）")
    folder = _clean_onedrive_folder(folder)
    files_folder = _clean_onedrive_folder(attachment_folder) if attachment_folder.strip() else f"{folder}/files"
    if tiers is not None:                    # 不给就按账号统一的备份设置；给了就是这个网盘单独设置
        _check_choices(tiers, keep, frequency, hour)
    generated = None if passphrase.strip() else generate_passphrase()
    secret = _checked_passphrase(passphrase.strip() or generated)
    row = create_connection(
        db, account_id=account_id, kind=KIND, name=name,
        config={"backend": BACKEND_ONEDRIVE, "client_id": client_id, "connected": False, "folder": folder,
                "attachment_folder": files_folder, **_own_config(tiers, include_secrets, keep)},
        secret_plain=json.dumps({"passphrase": secret}), secret_key=secret_key)
    if tiers is not None:
        _set_schedule(db, account_id, row.id, frequency, hour)
    else:
        sync_backup_schedules(db, account_id)
    return get_target(db, account_id, row.id), generated


def _looks_like_client_id(value: str) -> bool:
    parts = value.split("-")
    return (len(value) == 36 and [len(p) for p in parts] == [8, 4, 4, 4, 12]
            and all(c in "0123456789abcdefABCDEF" for c in value.replace("-", "")))


def _clean_onedrive_folder(folder: str) -> str:
    cleaned = _clean_folder(folder)
    from adapters.remote.onedrive import check_names  # 同一套「OneDrive 不收的文件名」规则
    try:
        check_names(cleaned)
    except RemoteStoreError as exc:
        raise StorageError(str(exc)) from exc
    return cleaned


def create_gdrive_target(
    db: Session, account_id: int, *, name: str, folder: str, passphrase: str, secret_key: str,
    attachment_folder: str = "", tiers: set[str] | None = None, include_secrets: bool = True,
    keep: int = DEFAULT_KEEP, frequency: str = "", hour: int = 3,
) -> tuple[Target, str | None]:
    """Google Drive 目标。授权要在 Google 页面上点同意，所以这里**不联网**：先存成「未连接」，再跳转登录。"""
    name = name.strip()
    if not name:
        raise StorageError("给这个存储目标起个名字")
    if any(t.name == name for t in list_targets(db, account_id)):
        raise StorageError(f"已经有叫「{name}」的存储目标了")
    if not google_configured():
        raise StorageError("服务器还没有配置 Google 应用（GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET）")
    folder = _clean_folder(folder)
    files_folder = _clean_folder(attachment_folder) if attachment_folder.strip() else f"{folder}/files"
    if tiers is not None:
        _check_choices(tiers, keep, frequency, hour)
    generated = None if passphrase.strip() else generate_passphrase()
    secret = _checked_passphrase(passphrase.strip() or generated)
    row = create_connection(
        db, account_id=account_id, kind=KIND, name=name,
        config={"backend": BACKEND_GDRIVE, "connected": False, "folder": folder,
                "attachment_folder": files_folder, **_own_config(tiers, include_secrets, keep)},
        secret_plain=json.dumps({"passphrase": secret}), secret_key=secret_key)
    if tiers is not None:
        _set_schedule(db, account_id, row.id, frequency, hour)
    else:
        sync_backup_schedules(db, account_id)
    return get_target(db, account_id, row.id), generated


def update_onedrive_target(
    db: Session, account_id: int, target_id: int, *, name: str | None = None, folder: str | None = None,
    attachment_folder: str | None = None, client_id: str | None = None,
) -> Target:
    """改 OneDrive 目标的名字、文件夹、应用 ID。换了应用 ID 就要重新授权（旧的刷新令牌属于旧应用）。"""
    row = _own(db, account_id, target_id)
    config = dict(row.config or {})
    new_name = row.name if name is None else name.strip()
    if not new_name:
        raise StorageError("给这个存储目标起个名字")
    if any(t.name == new_name and t.id != target_id for t in list_targets(db, account_id)):
        raise StorageError(f"已经有叫「{new_name}」的存储目标了")
    clean = _clean_folder if config.get("backend") == BACKEND_GDRIVE else _clean_onedrive_folder
    if folder is not None:
        config["folder"] = clean(folder)
    old_files = attachment_root(config)
    new_files = old_files if attachment_folder is None else clean(attachment_folder)
    pending = _pending_old_folder(config, old_files, new_files)
    config.update(attachment_folder=new_files, attachment_from=pending)
    own_app = config.get("backend") != BACKEND_GDRIVE and client_id is not None
    if own_app and client_id.strip() != config.get("client_id"):
        if not _looks_like_client_id(client_id.strip()):
            raise StorageError("应用（客户端）ID 是一串 36 位的 ID，形如 xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx")
        config.update(client_id=client_id.strip(), connected=False)
    update_connection(db, target_id, name=new_name, config=config)
    return get_target(db, account_id, target_id)


def onedrive_start(db: Session, account_id: int, target_id: int, *, secret_key: str, transport=None) -> dict:
    """开始设备码授权：向微软要一个临时码，存下来（加密），返回给页面显示的内容。"""
    from adapters.remote import ms_oauth
    row = _own(db, account_id, target_id)
    transport = transport or transport_override
    if row.config.get("backend") != BACKEND_ONEDRIVE:
        raise StorageError("这个目标不是 OneDrive")
    try:
        flow = ms_oauth.start_device_flow(effective_client_id(row.config), transport=transport)
    except RemoteStoreError as exc:
        raise StorageError(str(exc)) from exc
    data = _secret_data(db, target_id, secret_key=secret_key)
    data["flow"] = {"device_code": flow.device_code, "user_code": flow.user_code,
                    "verification_uri": flow.verification_uri, "expires_at": flow.expires_at,
                    "interval": flow.interval}
    _save_secret_data(db, target_id, data, secret_key=secret_key)
    return {"user_code": flow.user_code, "verification_uri": flow.verification_uri,
            "expires_at": flow.expires_at, "interval": flow.interval}


def onedrive_pending(db: Session, account_id: int, target_id: int, *, secret_key: str) -> dict | None:
    """正在等用户在微软页面上点同意的那次授权（页面刷新后还能接着显示）；没有或已过期返回 None。"""
    _own(db, account_id, target_id)
    flow = _secret_data(db, target_id, secret_key=secret_key).get("flow")
    if not flow or time.time() >= flow["expires_at"]:
        return None
    return {k: flow[k] for k in ("user_code", "verification_uri", "expires_at", "interval")}


def onedrive_poll(db: Session, account_id: int, target_id: int, *, secret_key: str, transport=None) -> str:
    """问微软一次。返回 `"pending"`（还没点完）或 `"connected"`（授权成功，已保存并测试过连接）。
    码过期、被拒绝、应用设置不对等抛 `StorageError`。"""
    from adapters.remote import ms_oauth
    row = _own(db, account_id, target_id)
    transport = transport or transport_override
    data = _secret_data(db, target_id, secret_key=secret_key)
    flow_data = data.get("flow")
    if not flow_data:
        raise StorageError("没有正在进行的授权，请重新点「连接 OneDrive」")
    flow = ms_oauth.DeviceFlow(flow_data["device_code"], flow_data["user_code"], flow_data["verification_uri"],
                               flow_data["expires_at"], flow_data["interval"])
    try:
        result = ms_oauth.poll_device_flow(effective_client_id(row.config), flow, transport=transport)
    except RemoteStoreError as exc:
        if "过期" in str(exc) or "拒绝" in str(exc):
            data.pop("flow", None)
            _save_secret_data(db, target_id, data, secret_key=secret_key)
        raise StorageError(str(exc)) from exc
    if isinstance(result, ms_oauth.Pending):
        return "pending"
    _save_connected(db, account_id, target_id, row, data, result, secret_key=secret_key, transport=transport)
    return "connected"


def _save_connected(db, account_id, target_id, row, data, tokens, *, secret_key: str, transport) -> None:
    """授权成功（设备码或跳转登录都一样）：存刷新令牌、标成已连接、马上真写一个小文件试一下。"""
    data.pop("flow", None)
    data.pop("auth", None)
    data["refresh_token"] = tokens.refresh_token
    _save_secret_data(db, target_id, data, secret_key=secret_key)
    update_connection(db, target_id, config={**row.config, "connected": True})
    with _token_lock:
        _access_tokens[(account_id, target_id)] = tokens
    provider = lambda force: tokens.access_token       # noqa: E731
    if row.config.get("backend") == BACKEND_GDRIVE:
        from adapters.remote.gdrive import GoogleDriveStore
        store: RemoteStore = GoogleDriveStore(provider, transport=transport)
    else:
        from adapters.remote.onedrive import OneDriveStore
        store = OneDriveStore(provider, transport=transport)
    try:
        probe(store, (row.config or {}).get("folder", DEFAULT_FOLDER))
        record_check_result(db, target_id, ok=True, message="连接正常")
    except (StorageError, RemoteStoreError) as exc:
        record_check_result(db, target_id, ok=False, message=str(exc))


AUTH_TTL_SECONDS = 900
CALLBACK_PATH = "/drives/onedrive/callback"      # 微软和 Google 共用这一个回调地址（已在微软应用里登记）


def _oauth_login(row: ConnectionDTO):
    """这个网盘登录用哪家：(模块, 客户端 ID, 客户端密钥或 None)。"""
    if row.config.get("backend") == BACKEND_GDRIVE:
        from adapters.remote import google_oauth
        if not google_configured():
            raise StorageError("服务器还没有配置 Google 应用（GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET）")
        return google_oauth, settings().google_client_id, settings().google_client_secret
    from adapters.remote import ms_oauth
    return ms_oauth, effective_client_id(row.config), None


def oauth_redirect_start(
    db: Session, account_id: int, target_id: int, redirect_uri: str, *, secret_key: str,
) -> str:
    """跳转登录第一步：存下一次性的校验值（state）和 PKCE verifier（加密），返回要让浏览器去的登录地址。
    微软和 Google 通用。"""
    row = _own(db, account_id, target_id)
    if row.config.get("backend") not in (BACKEND_ONEDRIVE, BACKEND_GDRIVE):
        raise StorageError("这个目标不需要在网页上授权")
    module, client_id, _secret = _oauth_login(row)
    verifier, challenge = module.new_pkce()
    state = secrets.token_urlsafe(24)
    data = _secret_data(db, target_id, secret_key=secret_key)
    data["auth"] = {"state": state, "verifier": verifier, "redirect_uri": redirect_uri,
                    "expires_at": time.time() + AUTH_TTL_SECONDS}
    _save_secret_data(db, target_id, data, secret_key=secret_key)
    return module.authorize_url(client_id, redirect_uri, state, challenge)


def oauth_redirect_finish(
    db: Session, account_id: int, *, state: str, code: str, secret_key: str, transport=None,
) -> Target:
    """跳转登录最后一步（对方跳回来时）：按 state 找到是哪个网盘发起的，核对后拿 code 换令牌。
    state 对不上、过期、不是自己的网盘一律拒绝，防止别人伪造回调。"""
    transport = transport or transport_override
    if not state or not code:
        raise StorageError("没有返回授权信息，请重新连接")
    for row in list_connections(db, account_id=account_id, kind=KIND):
        if row.config.get("backend") not in (BACKEND_ONEDRIVE, BACKEND_GDRIVE):
            continue
        data = _secret_data(db, row.id, secret_key=secret_key)
        auth = data.get("auth")
        if not auth or not secrets.compare_digest(str(auth.get("state", "")), state):
            continue
        data.pop("auth", None)                                   # 一次性：不管成败，用过就作废
        if time.time() >= auth["expires_at"]:
            _save_secret_data(db, row.id, data, secret_key=secret_key)
            raise StorageError("这次授权超过 15 分钟了，请重新点「连接」")
        module, client_id, client_secret = _oauth_login(row)
        try:
            if client_secret is None:
                tokens = module.exchange_code(client_id, code, auth["redirect_uri"], auth["verifier"],
                                              transport=transport)
            else:
                tokens = module.exchange_code(client_id, client_secret, code, auth["redirect_uri"],
                                              auth["verifier"], transport=transport)
        except RemoteStoreError as exc:
            _save_secret_data(db, row.id, data, secret_key=secret_key)
            raise StorageError(str(exc)) from exc
        _save_connected(db, account_id, row.id, row, data, tokens, secret_key=secret_key, transport=transport)
        return get_target(db, account_id, row.id)
    raise StorageError("没有找到这次授权对应的网盘（页面可能放太久，或已经完成过），请重新点「连接」")


def update_target(
    db: Session, account_id: int, target_id: int, *, tiers: set[str] | None = None, include_secrets: bool = True,
    keep: int = DEFAULT_KEEP, frequency: str = "", hour: int = 3, password: str = "", passphrase: str = "",
    secret_key: str,
    name: str | None = None, url: str | None = None, username: str | None = None, folder: str | None = None,
    attachment_folder: str | None = None,
) -> Target:
    """改连接信息；给了 `tiers` 才同时把备份内容/频率/份数设成这个网盘单独的；
    None、空密码、空口令表示不动。换口令只影响之后的备份。
    记录里存的是「文件夹/文件名」，改文件夹后旧备份仍找得到；换服务器则要旧文件也搬过去。"""
    row = _own(db, account_id, target_id)
    if tiers is not None:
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
    pending = _pending_old_folder(config, old_files, new_files)
    if password or passphrase.strip():
        old_password, old_passphrase = credentials(db, account_id, target_id, secret_key=secret_key)
        new_passphrase = _checked_passphrase(passphrase.strip()) if passphrase.strip() else old_passphrase
        rotate_secret(db, target_id, secret_key=secret_key, secret_plain=json.dumps(
            {"password": password or old_password, "passphrase": new_passphrase}))
    update_connection(db, target_id, name=new_name, config={
        **config, **connection, "attachment_folder": new_files, "attachment_from": pending,
        **(_own_config(tiers, include_secrets, keep))})
    if reconnect:
        record_check_result(db, target_id, ok=True, message="连接正常")
    if tiers is not None:                    # 给了备份设置 = 这个网盘改成单独设置；没给就不碰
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
