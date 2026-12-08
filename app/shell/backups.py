"""备份与迁移的 app 层编排：网页、REST（exe）、Telegram/AI 控制三个入口**共用**这一处。

组合：`app/shell/migration`（按账号导出/导入）+ `domain/backups`（记录、口令查看限速）+
`domain/accounts`（重新验证登录密码）。「做一次备份要哪几步」只有这一个住处。

口令规则（用户 2026-12-07 定）：默认由系统随机生成、用实例密钥加密存进记录，**查看要重新输登录密码**
（连输错 5 次锁 15 分钟）；调用方自带口令则不存，记录里标注「口令由你自己保管」。聊天/日志里不出现口令。
"""

from __future__ import annotations

import io
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from sqlalchemy.orm import Session

from app.shell import storage_targets
from app.shell.migration import (
    AccountImportReport,
    export_account_bundle,
    import_account_bundle,
    read_account_manifest,
)
from caps.remotestore import RemoteStoreError, RemoteUnavailable
from caps.sealedstream import check_passphrase
from caps.secrets import derive_key, encrypt
from domain.accounts import AccountDTO, InvalidCredentials, verify_password
from domain.backups import (
    BackupDTO,
    RevealLocked,
    check_reveal_allowed,
    create_record,
    delete_record,
    get_record,
    list_records,
    note_reveal_failure,
    reveal_passphrase,
    stored_passphrase,
    update_summary,
)
from infra.config import settings

KEEP_LOCAL = 10                       # 每个账号在本机最多留几份，旧的自动删
LARGE_UPLOAD_BYTES = 8 << 30          # 超过它不拦，但网页上传前要用户确认磁盘够
#: 网盘上单个文件的上限，更大的切成几段传。很多 WebDAV 前面有代理限制单次请求（Cloudflare 免费版
#: 100 MB），50 MB 留足余量，慢网速下一个请求也不会拖太久。
PART_BYTES = 50 << 20
_PART_ATTEMPTS = 3
_RETRY_SECONDS = 5
_INCOMING_TTL = 7 * 24 * 3600         # 传上来没导入的包保留几天（页面上能看到、能删）


class BackupError(Exception):
    """备份/导入出错，消息给人看（不含口令）。"""


class BadPassword(BackupError):
    """重新验证登录密码没过。`remaining` 是还剩几次机会。"""

    def __init__(self, remaining: int) -> None:
        super().__init__(f"登录密码不对，还可以再试 {remaining} 次")
        self.remaining = remaining


@dataclass(frozen=True)
class Paths:
    backups_dir: Path
    blob_root: Path
    secret_key: str                   # 连接凭据的密钥（purpose=connections）
    passphrase_key: str               # 备份口令的密钥（purpose=backup-passphrases）


def default_paths() -> Paths:
    cfg = settings()
    return Paths(
        backups_dir=cfg.blob_root.parent / "backups", blob_root=cfg.blob_root,
        secret_key=derive_key(cfg.app_secret_key, salt=cfg.app_secret_salt, purpose="connections"),
        passphrase_key=derive_key(cfg.app_secret_key, salt=cfg.app_secret_salt, purpose="backup-passphrases"))


def _app_version() -> str:
    try:
        import tomllib

        from infra.config import REPO_ROOT
        return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    except Exception:  # noqa: BLE001
        return "unknown"


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-") or "account"


@dataclass(frozen=True)
class CreatedBackup:
    record: BackupDTO
    passphrase: str | None            # 仅「系统生成」时给出，**只此一次**展示给用户；自带口令时为 None


#: `progress(阶段, 已完成字节, 总字节)`
Progress = Callable[[str, int, int], None]


@dataclass(frozen=True)
class _Exported:
    filename: str
    path: Path
    size_bytes: int
    summary: dict


def _export(db: Session, account: AccountDTO, *, tiers: set[str], include_secrets: bool, passphrase: str,
            managed_by: str, paths: Paths, progress: Progress | None = None) -> _Exported:
    """把包写到本机备份目录（还没留记录）。"""
    folder = paths.backups_dir / str(account.id)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    # 末尾的随机串：两个目标指向同一个网盘文件夹时，同一秒的备份不会互相覆盖
    # 内容写进文件名，在网盘或本地文件夹里一眼能分清；只用 ASCII（会进下载响应头）
    contents = [tier for tier in ("settings", "library", "files") if tier in tiers]
    if include_secrets:
        contents.append("keys")
    filename = (f"scholarmind-{_safe(account.username)}-{stamp}-{'-'.join(contents)}"
                f"-{uuid.uuid4().hex[:4]}.smb")
    path = folder / filename
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            manifest = export_account_bundle(
                db, account_id=account.id, tiers=tiers, include_secrets=include_secrets,
                secret_key=paths.secret_key, passphrase=passphrase, out=out, blob_root=paths.blob_root,
                app_version=_app_version(),
                progress=(lambda done, total: progress("打包", done, total)) if progress else None)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return _Exported(filename, path, path.stat().st_size, {
        "tables": manifest.tables, "blob_count": manifest.blob_count, "blob_bytes": manifest.blob_bytes,
        "secrets_count": manifest.secrets_count, "app_version": manifest.app_version,
        "passphrase_managed_by": managed_by})


def create_backup(
    db: Session, account: AccountDTO, *, tiers: set[str], include_secrets: bool,
    passphrase: str | None = None, paths: Paths | None = None, keep_passphrase: bool = False,
    progress: Progress | None = None,
) -> CreatedBackup:
    """导出这个账号勾选的内容，落到本机备份目录，留一条记录。`passphrase=None` → 系统生成并存档；
    `keep_passphrase` = 传进来的口令是系统事先生成的（后台备份走这条），同样存档。"""
    paths = paths or default_paths()
    generated = passphrase is None or keep_passphrase
    secret = passphrase if passphrase is not None else storage_targets.generate_passphrase()
    check_passphrase(secret)
    made = _export(db, account, tiers=tiers, include_secrets=include_secrets, passphrase=secret,
                   managed_by="system" if generated else "user", paths=paths, progress=progress)
    record = create_record(
        db, account_id=account.id, filename=made.filename, size_bytes=made.size_bytes,
        location=f"{account.id}/{made.filename}", tiers=sorted(tiers), include_secrets=include_secrets,
        summary=made.summary,
        passphrase_ciphertext=encrypt(secret, key=paths.passphrase_key) if generated else None)
    _prune(db, account.id, paths)
    return CreatedBackup(record, secret if generated else None)


# ── 网盘上的文件：可能是一个，也可能是几段 ─────────────────────────────

def part_paths(path: str, parts: int) -> list[str]:
    """分段的文件名仍以 `.smb` 结尾，序号补零，按名字排序就是拼接顺序。"""
    if parts <= 1:
        return [path]
    base = path.removesuffix(".smb")
    return [f"{base}.part{i:04d}of{parts:04d}.smb" for i in range(1, parts + 1)]


class _Slice:
    """文件里的一段，当成独立的可 seek 来源交给 `RemoteStore.put`。进度按整个文件报。"""

    def __init__(self, handle: BinaryIO, start: int, length: int, total: int = 0,
                 progress: Progress | None = None) -> None:
        self._handle, self._start, self._length, self._pos = handle, start, length, 0
        self._total, self._progress = total, progress

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = 0) -> int:
        self._pos = offset + (0, self._pos, self._length)[whence]
        return self._pos

    def read(self, size: int = -1) -> bytes:
        left = max(self._length - self._pos, 0)
        self._handle.seek(self._start + self._pos)
        data = self._handle.read(left if size is None or size < 0 else min(size, left))
        self._pos += len(data)
        if self._progress:
            self._progress("上传", self._start + self._pos, self._total)
        return data


def upload_file(store, path: str, local: Path, *, progress: Progress | None = None) -> int:
    """传到网盘并逐个核对大小，返回传成了几段。网盘暂时不可用时每段重试；
    最后还是失败就把已经传上去的段删掉，不留半份备份。"""
    size = local.stat().st_size
    parts = max(1, -(-size // PART_BYTES))
    names = part_paths(path, parts)
    done: list[str] = []
    try:
        with local.open("rb") as handle:
            for index, name in enumerate(names):
                length = min(PART_BYTES, size - index * PART_BYTES)
                done.append(name)
                _put_checked(store, name, _Slice(handle, index * PART_BYTES, length, size, progress), length)
    except Exception:
        for name in done:
            try:
                store.delete(name)
            except RemoteStoreError:
                pass                        # 网盘连不上：删不掉就留着，错误照原样往上报
        raise
    return parts


def _put_checked(store, name: str, source: _Slice, length: int) -> None:
    for attempt in range(1, _PART_ATTEMPTS + 1):
        try:
            source.seek(0)
            store.put(name, source)
            stored = store.stat(name)
            if stored is None or stored.size != length:
                raise RemoteUnavailable("上传后网盘上的文件大小对不上")
            return
        except RemoteUnavailable:
            if attempt == _PART_ATTEMPTS:
                raise
            time.sleep(_RETRY_SECONDS * attempt)


def _record_paths(record: BackupDTO) -> list[str]:
    return part_paths(record.location, int(record.summary.get("parts", 1)))


def create_remote_backup(
    db: Session, account: AccountDTO, target_id: int, *, tiers: set[str] | None = None,
    include_secrets: bool | None = None, paths: Paths | None = None, progress: Progress | None = None,
) -> BackupDTO:
    """备份到一个存储目标：本机生成 → 上传 → 核对大小 → 删本机副本 → 按保留份数删网盘上的旧备份。

    会自己 commit（上传可能很久，不能一直占着数据库写事务）。上传失败时本机副本留下并记一条记录，
    抛 `BackupError`。大文件耗时长，只在 worker 里调。`tiers` / `include_secrets` 不给就按存储目标的设置
    （手动「创建备份」时可以只导这一次想要的内容）；口令总是用目标的。
    """
    paths = paths or default_paths()
    try:
        target = storage_targets.get_target(db, account.id, target_id)
        _password, passphrase = storage_targets.credentials(db, account.id, target_id, secret_key=paths.secret_key)
    except storage_targets.StorageError as exc:
        raise BackupError(str(exc)) from exc
    if not passphrase:
        message = "这个存储目标没有备份口令（可能是导入设置时没带密钥），请重新填密码和口令"
        storage_targets.note_result(db, target_id, ok=False, message=message)
        db.commit()
        raise BackupError(message)
    tiers = set(target.tiers) if tiers is None else tiers
    include_secrets = target.include_secrets if include_secrets is None else include_secrets
    made = _export(db, account, tiers=tiers, include_secrets=include_secrets,
                   passphrase=passphrase, managed_by="target", paths=paths, progress=progress)
    db.commit()
    remote_path = f"{target.folder}/{made.filename}"
    common = {
        "account_id": account.id, "filename": made.filename, "size_bytes": made.size_bytes,
        "tiers": sorted(tiers), "include_secrets": include_secrets,
        "passphrase_ciphertext": encrypt(passphrase, key=paths.passphrase_key),
    }
    try:
        store = storage_targets.store_for(db, account.id, target_id, secret_key=paths.secret_key)
        parts = upload_file(store, remote_path, made.path, progress=progress)
    except Exception as exc:
        known = (BackupError, storage_targets.StorageError, RemoteStoreError)
        reason = str(exc) if isinstance(exc, known) else type(exc).__name__
        _drop_failed_copies(db, account.id, target_id, paths)
        create_record(db, location=f"{account.id}/{made.filename}", storage_ref=target_id,
                      summary={**made.summary, "target": target.name, "upload_error": reason}, **common)
        _prune(db, account.id, paths)
        message = f"上传失败：{reason}（本机留了一份，可在备份记录里下载）"
        storage_targets.note_result(db, target_id, ok=False, message=message)
        db.commit()
        raise BackupError(message) from exc
    record = create_record(db, location=remote_path, storage="remote", storage_ref=target_id,
                           summary={**made.summary, "target": target.name, "parts": parts}, **common)
    db.commit()                                   # 先把记录落库，再删本机副本
    made.path.unlink(missing_ok=True)
    _drop_failed_copies(db, account.id, target_id, paths)
    _prune_remote(db, account.id, target_id, target.keep, store)
    storage_targets.note_result(db, target_id, ok=True, message=f"备份成功：{made.filename}")
    db.commit()
    return record


def _drop_failed_copies(db: Session, account_id: int, target_id: int, paths: Paths) -> None:
    """同一个目标只留最近一次没传上去的本机副本，免得连续失败把磁盘填满。"""
    for old in list_records(db, account_id=account_id):
        if old.storage == "local" and old.storage_ref == target_id and old.summary.get("upload_error"):
            (paths.backups_dir / old.location).unlink(missing_ok=True)
            delete_record(db, account_id=account_id, record_id=old.id)


def _prune_remote(db: Session, account_id: int, target_id: int, keep: int, store) -> None:
    """只按记录删：网盘文件夹里别的实例或用户自己放的文件永远不碰。删不掉的记录留着下次再试。"""
    mine = [r for r in list_records(db, account_id=account_id)
            if r.storage == "remote" and r.storage_ref == target_id]
    for old in mine[keep:]:
        try:
            for path in _record_paths(old):
                store.delete(path)
        except RemoteStoreError:
            continue
        delete_record(db, account_id=account_id, record_id=old.id)


def _prune(db: Session, account_id: int, paths: Paths) -> None:
    # 只轮换本机上自己导出的；导入进来的文件由用户自己删，网盘上的按各目标的保留份数管
    exports = [r for r in list_records(db, account_id=account_id)
               if r.storage == "local" and r.summary.get("origin") != "import"]
    for old in exports[KEEP_LOCAL:]:
        (paths.backups_dir / old.location).unlink(missing_ok=True)
        delete_record(db, account_id=account_id, record_id=old.id)


def _store_of(db: Session, account_id: int, record: BackupDTO, paths: Paths):
    try:
        return storage_targets.store_for(db, account_id, record.storage_ref, secret_key=paths.secret_key)
    except storage_targets.StorageError as exc:
        raise BackupError(f"取不到网盘上的备份：{exc}") from exc


def delete_backup(db: Session, account_id: int, record_id: int, *, paths: Paths | None = None) -> None:
    """删文件和记录。网盘上删不掉就保留记录并报错；存储目标已经删了的只删记录。"""
    paths = paths or default_paths()
    record = get_record(db, account_id=account_id, record_id=record_id)
    if record.storage == "local":
        (paths.backups_dir / record.location).unlink(missing_ok=True)
    elif any(t.id == record.storage_ref for t in storage_targets.list_targets(db, account_id)):
        try:
            store = _store_of(db, account_id, record, paths)
            for path in _record_paths(record):
                store.delete(path)
        except RemoteStoreError as exc:
            raise BackupError(f"网盘上的文件没删掉，记录先留着：{exc}") from exc
    delete_record(db, account_id=account_id, record_id=record_id)


def remote_chunks(db: Session, account_id: int, record: BackupDTO, *, paths: Paths | None = None) -> Iterator[bytes]:
    """网盘上那份备份的字节流（服务器代为转发）。先读出第一块，连不上就在这里报错而不是下载到一半。"""
    paths = paths or default_paths()
    store = _store_of(db, account_id, record, paths)
    chunks = (chunk for path in _record_paths(record) for chunk in store.get(path))
    try:
        first = next(chunks, b"")
    except RemoteStoreError as exc:
        raise BackupError(f"从网盘读取失败：{exc}") from exc

    def stream() -> Iterator[bytes]:
        yield first
        yield from chunks

    return stream()


@contextmanager
def record_file(db: Session, account_id: int, record: BackupDTO, *, paths: Paths | None = None) -> Iterator[Path]:
    """记录对应的包在本机的路径；在网盘上的先取回到临时文件，用完删掉。"""
    paths = paths or default_paths()
    if record.storage == "local":
        yield local_file(record, paths=paths)
        return
    folder = paths.backups_dir / "_fetch"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uuid.uuid4().hex}.smb"
    try:
        try:
            with path.open("wb") as out:
                path.chmod(0o600)
                for chunk in remote_chunks(db, account_id, record, paths=paths):
                    out.write(chunk)
        except (RemoteStoreError, OSError) as exc:
            raise BackupError(f"从网盘取回备份失败：{exc}") from exc
        yield path
    finally:
        path.unlink(missing_ok=True)


def local_file(record: BackupDTO, *, paths: Paths | None = None) -> Path:
    """本机备份文件的路径（存在才返回，路径被限制在备份目录内）。"""
    paths = paths or default_paths()
    base = paths.backups_dir.resolve()
    path = (paths.backups_dir / record.location).resolve()
    if record.storage != "local" or base not in path.parents or not path.is_file():
        raise BackupError("备份文件不在本机（可能已被清理）")
    return path


def reveal(
    db: Session, account: AccountDTO, record_id: int, password: str, *, paths: Paths | None = None,
) -> str | None:
    """重新验证登录密码后给出口令。输错计数、锁定、审计都在这里串起来。返回 None = 口令是用户自带的，没存。"""
    paths = paths or default_paths()
    check_reveal_allowed(db, account_id=account.id, record_id=record_id)     # 被锁 → RevealLocked
    try:
        verify_password(db, username_or_email=account.username, password=password)
    except InvalidCredentials:
        remaining = note_reveal_failure(db, account_id=account.id, record_id=record_id)
        db.commit()                                                          # 失败计数必须落库
        if remaining == 0:
            check_reveal_allowed(db, account_id=account.id, record_id=record_id)   # 刚被锁：直接抛 RevealLocked
        raise BadPassword(remaining) from None
    return reveal_passphrase(db, account_id=account.id, record_id=record_id, key=paths.passphrase_key)


# ── 导入 ───────────────────────────────────────────────────────────────

def free_bytes(*, paths: Paths | None = None) -> int:
    """存备份的那块磁盘还剩多少。备份目录可能还没建，往上找到存在的一级。"""
    folder = (paths or default_paths()).backups_dir.resolve()
    while not folder.exists():
        folder = folder.parent
    return shutil.disk_usage(folder).free


def stage_upload(account_id: int, source: BinaryIO, *, name: str = "", paths: Paths | None = None) -> str:
    """把上传的迁移包先存到暂存目录，返回凭据（token）；预览→确认两步之间用它。

    不限大小：迁移包随文献文件增长。磁盘写不下时删掉半截文件并说明原因。
    """
    paths = paths or default_paths()
    incoming = paths.backups_dir / "_incoming" / str(account_id)
    incoming.mkdir(parents=True, exist_ok=True)
    _clean_incoming(incoming)
    token = uuid.uuid4().hex
    path = incoming / f"{token}.smb"
    try:
        with path.open("wb") as out:
            path.chmod(0o600)
            while chunk := source.read(1 << 20):
                out.write(chunk)
    except OSError as exc:
        path.unlink(missing_ok=True)
        raise BackupError(f"保存上传文件失败（磁盘空间可能不够）：{exc.strerror or exc}") from exc
    if name:
        path.with_suffix(".name").write_text(Path(name).name[:200], encoding="utf-8")
    return token


@dataclass(frozen=True)
class StagedUpload:
    token: str
    name: str              # 原文件名；旧版本传的没有记
    size_bytes: int
    uploaded_at: datetime


def list_uploads(account_id: int, *, paths: Paths | None = None) -> list[StagedUpload]:
    """传到服务器、还没导入的包（新的在前）。"""
    folder = (paths or default_paths()).backups_dir / "_incoming" / str(account_id)
    found = []
    for path in folder.glob("*.smb"):
        note = path.with_suffix(".name")
        info = path.stat()
        found.append(StagedUpload(
            path.stem, note.read_text(encoding="utf-8") if note.is_file() else "", info.st_size,
            datetime.fromtimestamp(info.st_mtime, UTC)))
    return sorted(found, key=lambda u: u.uploaded_at, reverse=True)


def discard_upload(account_id: int, token: str, *, paths: Paths | None = None) -> None:
    _remove_upload(_staged(account_id, token, paths or default_paths()))


def _remove_upload(path: Path) -> None:
    path.unlink(missing_ok=True)
    path.with_suffix(".name").unlink(missing_ok=True)


class ChunkOutOfOrder(BackupError):
    """这一块接不上已经收到的部分；`received` 告诉浏览器从哪里续。"""

    def __init__(self, received: int) -> None:
        super().__init__("上传的分块接不上，从已收到的位置续传")
        self.received = received


def append_chunk(
    account_id: int, token: str, offset: int, source: BinaryIO, *, name: str = "", paths: Paths | None = None,
) -> tuple[str, int]:
    """分块上传：每个请求很小，不会被反向代理的请求超时掐断。`token` 为空表示第一块。返回 (token, 已收字节)。"""
    paths = paths or default_paths()
    if not token:
        token = stage_upload(account_id, io.BytesIO(), name=name, paths=paths)
    path = _staged(account_id, token, paths)
    received = path.stat().st_size
    if offset != received:
        raise ChunkOutOfOrder(received)
    try:
        with path.open("ab") as out:
            while chunk := source.read(1 << 20):
                out.write(chunk)
    except OSError as exc:
        path.unlink(missing_ok=True)
        raise BackupError(f"保存上传文件失败（磁盘空间可能不够）：{exc.strerror or exc}") from exc
    return token, path.stat().st_size


def _clean_incoming(folder: Path) -> None:
    for old in folder.glob("*.smb"):
        if time.time() - old.stat().st_mtime > _INCOMING_TTL:
            _remove_upload(old)


def _staged(account_id: int, token: str, paths: Paths) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        raise BackupError("上传已过期，请重新选择文件")
    path = paths.backups_dir / "_incoming" / str(account_id) / f"{token}.smb"
    if not path.is_file():
        raise BackupError("上传已过期，请重新选择文件")
    return path


def import_staged(
    db: Session, account_id: int, token: str, passphrase: str, *, dry_run: bool, only: set[str] | None = None,
    new_names: dict[int, str] | None = None, paths: Paths | None = None,
) -> AccountImportReport:
    """预览（dry_run）或正式导入暂存的包。正式导入成功后，这个文件移进备份记录（可再导入、可删）。"""
    paths = paths or default_paths()
    path = _staged(account_id, token, paths)
    with path.open("rb") as src:
        report = import_account_bundle(db, account_id=account_id, src=src, passphrase=passphrase,
                                       secret_key=paths.secret_key, blob_root=paths.blob_root, dry_run=dry_run,
                                       only=only, new_names=new_names)
    if not dry_run:
        _file_into_records(db, account_id, path, report, only, new_names, paths)
    return report


def _history_entry(report: AccountImportReport, only: set[str] | None, new_names: dict[int, str] | None) -> dict:
    chosen = [p for p in report.parts if only is None or p["key"] in only]
    libraries = []
    if only is None or "library" in only:
        libraries = [(new_names or {}).get(lib["id"]) or lib["suggested"] for lib in report.libraries]
    return {"at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M"), "libraries": libraries,
            "parts": [f"{p['label'].split('（')[0].split('——')[0]}：{p['detail']}" for p in chosen]}


def _file_into_records(db, account_id: int, path: Path, report, only, new_names, paths: Paths) -> None:
    note = path.with_suffix(".name")
    original = note.read_text(encoding="utf-8") if note.is_file() else ""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    filename = f"imported-{stamp}-{path.stem[:6]}.smb"
    folder = paths.backups_dir / str(account_id)
    folder.mkdir(parents=True, exist_ok=True)
    path.rename(folder / filename)
    note.unlink(missing_ok=True)
    manifest = report.manifest
    create_record(
        db, account_id=account_id, filename=original or filename, size_bytes=(folder / filename).stat().st_size,
        location=f"{account_id}/{filename}", tiers=list(manifest.tiers), include_secrets=bool(manifest.secrets_count),
        summary={"origin": "import", "imports": [_history_entry(report, only, new_names)]},
        passphrase_ciphertext=None)


def import_record(
    db: Session, account_id: int, record_id: int, passphrase: str, *, dry_run: bool, only: set[str] | None = None,
    new_names: dict[int, str] | None = None, paths: Paths | None = None,
) -> AccountImportReport:
    """导入一份记录里的备份（页面、REST、AI 控制共用）。"""
    paths = paths or default_paths()
    record = get_record(db, account_id=account_id, record_id=record_id)
    if not passphrase:                                  # 没给口令：用系统替这份备份存的那个
        passphrase = stored_passphrase(db, account_id=account_id, record_id=record_id, key=paths.passphrase_key)
        if not passphrase:
            raise BackupError("这份备份的口令是你自己保管的，请把口令一起给出来")
    with record_file(db, account_id, record, paths=paths) as path, path.open("rb") as src:
        report = import_account_bundle(db, account_id=account_id, src=src, passphrase=passphrase,
                                       secret_key=paths.secret_key, blob_root=paths.blob_root, dry_run=dry_run,
                                       only=only, new_names=new_names)
    if not dry_run:
        summary = dict(record.summary)
        summary["imports"] = [*summary.get("imports", []), _history_entry(report, only, new_names)][-20:]
        update_summary(db, account_id=account_id, record_id=record_id, summary=summary)
    return report


def describe_upload(account_id: int, token: str, passphrase: str, *, paths: Paths | None = None):
    paths = paths or default_paths()
    with _staged(account_id, token, paths).open("rb") as src:
        return read_account_manifest(src, passphrase)


__all__ = [
    "KEEP_LOCAL", "LARGE_UPLOAD_BYTES", "ChunkOutOfOrder", "append_chunk",
    "StagedUpload", "list_uploads", "discard_upload",
    "free_bytes", "BackupError", "BadPassword", "CreatedBackup", "Paths", "RevealLocked", "create_backup",
    "create_remote_backup", "default_paths", "delete_backup", "describe_upload", "import_record", "import_staged",
    "local_file", "record_file", "remote_chunks", "reveal", "stage_upload",
]
