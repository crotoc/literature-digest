"""分库布局的整实例迁移包。和单库版同一种外壳（口令加密的顺序 tar），里面是：

    manifest.json                     `layout: "split"`
    data/control.sqlite3
    data/accounts/<id>.sqlite3
    data/libraries/<id>.sqlite3
    blobs/sha256/…

每个库用 SQLite 在线备份各取一份快照：**库与库之间没有同一时刻的保证**，要严格一致请先停服务。
取快照的顺序是 控制库 → 账号库 → 文库库：账号里引用的文库内容总是写在前面，后取的文库快照里一定有。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tarfile
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from cryptography.fernet import Fernet

from app.shell.migration.service import (
    _BLOB_NAME,
    _BLOB_PREFIX,
    _COPY_CHUNK,
    _MANIFEST,
    FORMAT,
    ImportReport,
    Manifest,
    MigrationError,
    TargetNotEmpty,
    _add_bytes,
    _blob_files,
    _first_manifest,
    _inspect_db,
    _open_tar,
    _private_dir,
    _snapshot,
    _store_blob,
    _target_has_data,
)
from app.shell.migration.upgrade import UpgradeError, upgrade_tenants
from caps.sealedstream import SealedStreamError, SealWriter, check_passphrase
from domain.connections import rewrap_secrets
from infra.db import session_for_url

_PREFIX = "data/"
_NAME = re.compile(r"\Adata/(control\.sqlite3|(accounts|libraries)/[0-9]+\.sqlite3)\Z")
_PARTS = ("control.sqlite3", "accounts", "libraries")


def _database_files(data_root: Path) -> list[str]:
    """要打包的库文件（相对 `data_root`），按取快照的顺序。只认控制库里登记过的账号和文库。"""
    control = data_root / "control.sqlite3"
    if not control.is_file():
        raise MigrationError(f"找不到控制库：{control}")
    connection = sqlite3.connect(str(control))
    try:
        accounts = [r[0] for r in connection.execute("SELECT id FROM accounts ORDER BY id")]
        libraries = [r[0] for r in connection.execute("SELECT id FROM libraries ORDER BY id")]
    finally:
        connection.close()
    names = ["control.sqlite3"]
    names += [f"accounts/{i}.sqlite3" for i in accounts]
    names += [f"libraries/{i}.sqlite3" for i in libraries]
    return [n for n in names if (data_root / n).is_file()]        # 从没打开过的库还没有文件


def _rewrap(database: Path, *, from_key: str, to_key: str) -> int:
    with session_for_url(f"sqlite:///{database}") as session:
        count = rewrap_secrets(session, from_key=from_key, to_key=to_key)
        session.commit()
    return count


def export_split_bundle(
    *, data_root: Path, blob_root: Path, secret_key: str, passphrase: str, out: BinaryIO,
    app_version: str, include_blobs: bool = True, work_dir: Path | None = None,
) -> Manifest:
    check_passphrase(passphrase)
    names = _database_files(data_root)
    tmp = _private_dir(work_dir, "smb-export-")
    try:
        portable_key = Fernet.generate_key().decode()
        tables: dict[str, int] = {}
        secrets_count = db_bytes = 0
        for name in names:
            snap = tmp / name
            snap.parent.mkdir(parents=True, exist_ok=True)
            _snapshot(data_root / name, snap)
            if name.startswith("accounts/"):
                secrets_count += _rewrap(snap, from_key=secret_key, to_key=portable_key)
            _revision, counts = _inspect_db(snap)
            for table, count in counts.items():
                tables[table] = tables.get(table, 0) + count
            db_bytes += snap.stat().st_size
        blobs = _blob_files(blob_root) if include_blobs else []
        manifest = Manifest(
            format=FORMAT, app_version=app_version, alembic_revision=None,
            created_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), includes_blobs=include_blobs,
            blob_count=len(blobs), blob_bytes=sum(size for _n, _p, size in blobs), db_bytes=db_bytes,
            secrets_count=secrets_count, tables=tables, portable_key=portable_key, layout="split")
        with SealWriter(out, passphrase) as writer, tarfile.open(fileobj=writer, mode="w|") as tar:
            _add_bytes(tar, _MANIFEST, json.dumps(asdict(manifest), ensure_ascii=False).encode())
            for name in names:
                tar.add(str(tmp / name), arcname=f"{_PREFIX}{name}")
            for arcname, path, _size in blobs:
                tar.add(str(path), arcname=arcname)
        return manifest
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def import_split_bundle(
    *, src: BinaryIO, passphrase: str, data_root: Path, blob_root: Path, secret_key: str,
    force: bool = False, dry_run: bool = False,
) -> ImportReport:
    """离线导入。全部内容验完才换入；已有数据要 `force`，旧文件挪进 `pre-import-<时间>/`。"""
    reader, tar = _open_tar(src, passphrase)
    manifest = _first_manifest(tar)
    if manifest.kind != "instance" or manifest.layout != "split":
        raise MigrationError("这不是分库布局的整实例包（单库的包请先用单库实例导入，再用 split 拆分）")
    has_data = _target_has_data(data_root / "control.sqlite3")
    if dry_run:
        return ImportReport(manifest, True, has_data)
    if has_data and not force:
        raise TargetNotEmpty("目标实例里已经有账号数据。确认要覆盖请加 force（旧数据会先挪到备份目录）")

    data_root.mkdir(parents=True, exist_ok=True)
    stage = _private_dir(data_root, ".import-")
    added = present = 0
    try:
        for member in tar:
            if member.name == _MANIFEST:
                continue
            if member.name.startswith(_PREFIX) and member.isreg() and _NAME.match(member.name):
                target = stage / member.name[len(_PREFIX):]
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("wb") as handle:
                    shutil.copyfileobj(tar.extractfile(member), handle, _COPY_CHUNK)
            elif member.name.startswith(_BLOB_PREFIX) and member.isreg() and _BLOB_NAME.match(member.name):
                if _store_blob(tar.extractfile(member), blob_root, _BLOB_NAME.match(member.name).group(1)):
                    added += 1
                else:
                    present += 1
            else:
                raise MigrationError(f"迁移包里有不认识的内容：{member.name!r}")
        while reader.read(_COPY_CHUNK):
            pass
        if not (stage / "control.sqlite3").is_file():
            raise MigrationError("迁移包里没有控制库")
        for database in sorted(stage.rglob("*.sqlite3")):
            _inspect_db(database)
        try:
            upgrade_tenants(stage)                  # 旧版本导出的包：换入之前先升到当前结构
        except UpgradeError as exc:
            raise MigrationError(str(exc)) from exc
        for database in sorted(stage.rglob("*.sqlite3")):
            if database.parent.name == "accounts":
                _rewrap(database, from_key=manifest.portable_key, to_key=secret_key)
        backup = _swap(stage, data_root)
    except SealedStreamError as exc:
        raise MigrationError(f"迁移包校验失败：{exc}") from exc
    except tarfile.TarError as exc:
        raise MigrationError("迁移包内容损坏") from exc
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return ImportReport(manifest, False, has_data, added, present, backup)


def _swap(stage: Path, data_root: Path) -> Path | None:
    old = [data_root / f"{part}{suffix}" for part in _PARTS for suffix in ("", "-wal", "-shm")]
    old = [p for p in old if p.exists()]
    backup = None
    if old:
        backup = data_root / f"pre-import-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"
        backup.mkdir(mode=0o700)
        for path in old:
            shutil.move(str(path), str(backup / path.name))
    for part in _PARTS:
        if (stage / part).exists():
            os.replace(stage / part, data_root / part)
    return backup


__all__ = ["export_split_bundle", "import_split_bundle"]
