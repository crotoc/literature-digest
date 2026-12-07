"""完整迁移包：把整个实例（数据库 + 文献文件 + 凭据）打成一个口令加密的文件，导入到新环境即可用。

包的结构（外层是 `caps.sealedstream` 的口令加密流，里面是顺序 tar）：
    manifest.json          必须是第一个成员：版本、数据库迁移版本、文件数、凭据密钥……
    db.sqlite3             用 SQLite 在线备份拿到的一致性快照（不是直接拷文件）
    blobs/sha256/ab/cd/<摘要>   文献文件（可用 include_blobs=False 跳过）

**凭据怎么搬**：连接凭据（AI 的 API key、邮箱、Telegram 令牌…）用本实例 `.env` 里的密钥加密存库，
新实例的密钥不同，直接拷库会解不开。所以导出时在快照里把它们换成一把**一次性密钥**加密，这把密钥放在
manifest 里（整个包本来就口令加密）；导入时再换成目标实例自己的密钥。快照里没有明文，临时文件目录权限 700 且用完即删。

**导入是离线操作**：目标库要么不存在/没有账号，要么显式 `force`（旧库会先改名备份）。流程是
先把全部内容验完（口令、整包完整性、每个文件的摘要）再换库，中途任何失败都不动目标库。
不碰 `bot_state/`（机器人令牌和 Telegram 偏移量属于本机，新环境重新生成）。

本模块不 import app，数据库迁移版本检查/升级由调用方（`app/migrate`）以回调传入。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from cryptography.fernet import Fernet

from caps.sealedstream import SealedStreamError, SealReader, SealWriter, check_passphrase
from domain.connections import rewrap_secrets
from infra.db import session_for_url

FORMAT = 1
_MANIFEST = "manifest.json"
_DB = "db.sqlite3"
_BLOB_PREFIX = "blobs/sha256/"
_BLOB_NAME = re.compile(r"\Ablobs/sha256/[0-9a-f]{2}/[0-9a-f]{2}/([0-9a-f]{64})\Z")
_COPY_CHUNK = 1 << 20


class MigrationError(Exception):
    """迁移出错，消息给人看（不含口令/密钥）。"""


class TargetNotEmpty(MigrationError):
    """目标库里已经有账号数据；要覆盖必须显式 force。"""


@dataclass(frozen=True)
class Manifest:
    format: int
    app_version: str
    alembic_revision: str | None
    created_at: str
    includes_blobs: bool
    blob_count: int
    blob_bytes: int
    db_bytes: int
    secrets_count: int
    tables: dict[str, int]
    portable_key: str = field(repr=False, default="")
    kind: str = "instance"                         # instance=整实例（命令行） | account=按账号（UI/REST）
    tiers: list[str] = field(default_factory=list)  # account 包里勾了哪几档
    layout: str = "single"                          # 整实例包的数据库布局：single | split

    def public(self) -> dict:
        """给人看/打印的版本：不含一次性密钥。"""
        data = asdict(self)
        data.pop("portable_key")
        return data


@dataclass(frozen=True)
class ImportReport:
    manifest: Manifest
    dry_run: bool
    target_has_data: bool
    blobs_added: int = 0
    blobs_already_present: int = 0
    backup_path: Path | None = None


# ── 小工具 ─────────────────────────────────────────────────────────────

def _private_dir(parent: Path | None, prefix: str) -> Path:
    path = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    path.chmod(0o700)
    return path


def _snapshot(database: Path, dest: Path) -> None:
    source = sqlite3.connect(str(database))
    target = sqlite3.connect(str(dest))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def _inspect_db(path: Path) -> tuple[str | None, dict[str, int]]:
    conn = sqlite3.connect(str(path))
    try:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise MigrationError("数据库快照没通过完整性检查，已中止")
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts = {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
        revision = None
        if "alembic_version" in tables:
            row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
            revision = row[0] if row else None
        return revision, counts
    finally:
        conn.close()


def _target_has_data(database: Path) -> bool:
    if not database.exists():
        return False
    conn = sqlite3.connect(str(database))
    try:
        has_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'").fetchone()
        return bool(has_table and conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0])
    finally:
        conn.close()


def _blob_files(blob_root: Path) -> list[tuple[str, Path, int]]:
    base = blob_root / "sha256"
    if not base.is_dir():
        return []
    out = []
    for path in sorted(base.rglob("*")):
        if path.is_file() and re.fullmatch(r"[0-9a-f]{64}", path.name):
            out.append((f"blobs/{path.relative_to(blob_root).as_posix()}", path, path.stat().st_size))
    return out


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mtime = int(datetime.now(UTC).timestamp())
    info.mode = 0o600
    tar.addfile(info, io.BytesIO(data))


def _parse_manifest(raw: bytes) -> Manifest:
    try:
        data = json.loads(raw)
        manifest = Manifest(**data)
    except (ValueError, TypeError) as exc:
        raise MigrationError("manifest 看不懂，迁移包可能已损坏") from exc
    if manifest.format > FORMAT:
        raise MigrationError(f"迁移包是更新的格式（{manifest.format}），请先升级程序")
    return manifest


def _open_tar(src: BinaryIO, passphrase: str) -> tuple[SealReader, tarfile.TarFile]:
    reader = SealReader(src, passphrase)
    try:
        return reader, tarfile.open(fileobj=reader, mode="r|")
    except tarfile.TarError as exc:
        raise MigrationError("迁移包内容损坏") from exc


def _first_manifest(tar: tarfile.TarFile) -> Manifest:
    member = tar.next()
    if member is None or member.name != _MANIFEST:
        raise MigrationError("这不是 ScholarMind 迁移包（缺少 manifest）")
    return _parse_manifest(tar.extractfile(member).read())


# ── 导出 ───────────────────────────────────────────────────────────────

def export_bundle(
    *, database: Path, blob_root: Path, secret_key: str, passphrase: str, out: BinaryIO,
    app_version: str, include_blobs: bool = True, work_dir: Path | None = None,
) -> Manifest:
    """导出完整迁移包到 `out`（二进制文件对象）。数据库必须是 SQLite 文件。"""
    check_passphrase(passphrase)
    if not database.is_file():
        raise MigrationError(f"找不到数据库文件：{database}")
    tmp = _private_dir(work_dir, "smb-export-")
    try:
        snap = tmp / _DB
        _snapshot(database, snap)
        portable_key = Fernet.generate_key().decode()
        with session_for_url(f"sqlite:///{snap}") as session:
            secrets_count = rewrap_secrets(session, from_key=secret_key, to_key=portable_key)
            session.commit()
        revision, tables = _inspect_db(snap)
        blobs = _blob_files(blob_root) if include_blobs else []
        manifest = Manifest(
            format=FORMAT, app_version=app_version, alembic_revision=revision,
            created_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), includes_blobs=include_blobs,
            blob_count=len(blobs), blob_bytes=sum(size for _n, _p, size in blobs),
            db_bytes=snap.stat().st_size, secrets_count=secrets_count, tables=tables, portable_key=portable_key)
        with SealWriter(out, passphrase) as writer, tarfile.open(fileobj=writer, mode="w|") as tar:
            data = {k: v for k, v in asdict(manifest).items() if k != "layout"}   # 单库包保持旧格式
            _add_bytes(tar, _MANIFEST, json.dumps(data, ensure_ascii=False).encode())
            tar.add(str(snap), arcname=_DB)
            for arcname, path, _size in blobs:
                tar.add(str(path), arcname=arcname)
        return manifest
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── 查看 / 导入 ─────────────────────────────────────────────────────────

def read_manifest(src: BinaryIO, passphrase: str) -> Manifest:
    """只看包的概要（口令要对）。不读后面的内容。"""
    _reader, tar = _open_tar(src, passphrase)
    return _first_manifest(tar)


def import_bundle(
    *, src: BinaryIO, passphrase: str, database: Path, blob_root: Path, secret_key: str,
    known_revisions: set[str] | None = None, force: bool = False, dry_run: bool = False,
    upgrade: Callable[[], None] | None = None,
) -> ImportReport:
    """把迁移包导入本实例（离线：先停掉 web/worker/bot）。`dry_run` 只预览，什么都不写。"""
    reader, tar = _open_tar(src, passphrase)
    manifest = _first_manifest(tar)
    if manifest.kind != "instance":
        raise MigrationError("这是按账号导出的包（设置/文献库），请在网页「备份与迁移」里导入；整实例迁移才用命令行")
    if manifest.layout != "single":
        raise MigrationError("这是分库布局的包：目标实例要设置 TENANCY=split 才能导入")
    if known_revisions is not None and manifest.alembic_revision and manifest.alembic_revision not in known_revisions:
        raise MigrationError(
            f"迁移包的数据库版本（{manifest.alembic_revision}）比当前程序新，请先升级程序再导入")
    has_data = _target_has_data(database)
    if dry_run:                                   # 预览只报告事实（含「目标里已有数据」），不拦
        return ImportReport(manifest, True, has_data)
    if has_data and not force:
        raise TargetNotEmpty("目标数据库里已经有账号数据。确认要覆盖请加 force（旧库会先改名备份）")

    database.parent.mkdir(parents=True, exist_ok=True)
    stage = _private_dir(database.parent, ".import-")
    added = present = 0
    staged_db = stage / _DB
    try:
        for member in tar:
            if member.name == _MANIFEST:             # 流式读取会把已经读过的第一个成员再给一遍
                continue
            if member.name == _DB and member.isreg():
                with staged_db.open("wb") as handle:
                    shutil.copyfileobj(tar.extractfile(member), handle, _COPY_CHUNK)
            elif member.name.startswith(_BLOB_PREFIX):
                match = _BLOB_NAME.match(member.name)
                if not match or not member.isreg():
                    raise MigrationError(f"迁移包里有不合法的文件名：{member.name!r}")
                if _store_blob(tar.extractfile(member), blob_root, match.group(1)):
                    added += 1
                else:
                    present += 1
            else:
                raise MigrationError(f"迁移包里有不认识的内容：{member.name!r}")
        while reader.read(_COPY_CHUNK):          # 读到结尾：确认最后一块、没有多余数据
            pass
        if not staged_db.is_file():
            raise MigrationError("迁移包里没有数据库")
        _inspect_db(staged_db)
        with session_for_url(f"sqlite:///{staged_db}") as session:
            rewrap_secrets(session, from_key=manifest.portable_key, to_key=secret_key)
            session.commit()
        backup = _swap_database(staged_db, database)
    except SealedStreamError as exc:
        raise MigrationError(f"迁移包校验失败：{exc}") from exc
    except tarfile.TarError as exc:
        raise MigrationError("迁移包内容损坏") from exc
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    if upgrade is not None:
        upgrade()
    return ImportReport(manifest, False, has_data, added, present, backup)


def _store_blob(source: BinaryIO, blob_root: Path, digest: str) -> bool:
    """边读边算摘要，对得上才放进去（True=新增，False=本来就有）。摘要对不上说明包里的文件坏了。"""
    final = blob_root / "sha256" / digest[:2] / digest[2:4] / digest
    staging = blob_root / ".tmp"
    staging.mkdir(parents=True, exist_ok=True)
    tmp = staging / f"import-{uuid.uuid4().hex}"
    sha = hashlib.sha256()
    try:
        with tmp.open("wb") as handle:
            while chunk := source.read(_COPY_CHUNK):
                sha.update(chunk)
                handle.write(chunk)
        if sha.hexdigest() != digest:
            raise MigrationError(f"文件摘要对不上，迁移包已损坏：{digest[:12]}…")
        if final.exists():
            return False
        final.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp, final)
        return True
    finally:
        tmp.unlink(missing_ok=True)


def _swap_database(staged: Path, database: Path) -> Path | None:
    backup = None
    if database.exists():
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        backup = database.with_name(f"{database.name}.pre-import-{stamp}")
        for suffix in ("", "-wal", "-shm"):
            old = Path(str(database) + suffix)
            if old.exists():
                shutil.move(str(old), str(backup) + suffix)
    os.replace(staged, database)
    return backup
