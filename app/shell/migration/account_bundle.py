"""按账号的迁移包：口令加密的 tar，里面是 `manifest.json`、`data/<表>.json`、（可选）`blobs/…`。
数据怎么选、怎么重映射见 `account_scope.py`；加密流和 blob 校验复用 `service.py`。"""

from __future__ import annotations

import json
import tarfile
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from cryptography.fernet import Fernet
from sqlalchemy.orm import Session

from app.shell.migration.account_scope import (
    TIERS,
    AccountScopeError,
    TableReport,
    choose_parts,
    describe_parts,
    existing_library_names,
    export_rows,
    import_rows,
    selected_specs,
    unique_name,
)
from app.shell.migration.service import (
    FORMAT,
    Manifest,
    MigrationError,
    _add_bytes,
    _blob_files,
    _first_manifest,
    _open_tar,
    _store_blob,
)
from caps.sealedstream import SealedStreamError, SealWriter, check_passphrase
from caps.secrets import decrypt, encrypt

_DATA_PREFIX = "data/"


@dataclass(frozen=True)
class AccountImportReport:
    manifest: Manifest
    dry_run: bool
    tables: dict[str, TableReport]
    blobs_added: int = 0
    blobs_already_present: int = 0
    #: 包里有哪几项可选（不受 `only` 影响）
    parts: list = field(default_factory=list)
    #: 包里的文库：{id, name, works, exists, suggested}，给页面提示重名、让用户改名
    libraries: list = field(default_factory=list)

    def kept(self) -> list[tuple[str, list[str]]]:
        """因为同名而保留现有版本的设置。"""
        labels = (("connections", "连接"), ("ai_review_templates", "点评模板"), ("ai_tag_templates", "标签模板"),
                  ("naming_templates", "命名模板"), ("intents", "研究意图"), ("settings_account", "账号偏好"))
        return [(label, self.tables[t].kept_names) for t, label in labels
                if t in self.tables and self.tables[t].kept_names]

    def summary(self) -> dict:
        return {t: {"新增": r.exported_or_added, "已存在": r.already_present, "跳过": r.skipped}
                for t, r in self.tables.items() if r.exported_or_added or r.already_present or r.skipped}


def export_account_bundle(
    db: Session, *, account_id: int, tiers: Iterable[str], include_secrets: bool, secret_key: str,
    passphrase: str, out: BinaryIO, blob_root: Path, app_version: str,
    progress: Callable[[int, int], None] | None = None,
) -> Manifest:
    """导出这个账号勾选的内容。`tiers` ⊆ {settings, library, files}。
    `progress(已写字节, 总字节)` 只在写文献文件时调，此时数据库行已经全部读出来了。"""
    check_passphrase(passphrase)
    chosen = set(tiers)
    if not chosen:
        raise AccountScopeError("至少要选一项导出内容")
    if "files" in chosen and "library" not in chosen:
        raise AccountScopeError("导出文献文件要同时导出文献库数据")
    portable_key = Fernet.generate_key().decode()
    rows = export_rows(db, account_id, chosen, include_secrets=include_secrets,
                       rewrap=lambda cipher: encrypt(decrypt(cipher, key=secret_key), key=portable_key))
    blobs: list[tuple[str, Path, int]] = []
    if "files" in chosen:
        wanted = {r["digest"] for r in rows.get("attachments", []) if r.get("digest")}
        blobs = [b for b in _blob_files(blob_root) if b[1].name in wanted]
    manifest = Manifest(
        format=FORMAT, app_version=app_version, alembic_revision=None,
        created_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), includes_blobs="files" in chosen,
        blob_count=len(blobs), blob_bytes=sum(size for _n, _p, size in blobs), db_bytes=0,
        secrets_count=sum(1 for r in rows.get("connections", []) if r.get("secret_ciphertext")),
        tables={t: len(r) for t, r in rows.items()}, portable_key=portable_key,
        kind="account", tiers=sorted(chosen))
    with SealWriter(out, passphrase) as writer, tarfile.open(fileobj=writer, mode="w|") as tar:
        _add_bytes(tar, "manifest.json", json.dumps(asdict(manifest), ensure_ascii=False).encode())
        for table, table_rows in rows.items():
            _add_bytes(tar, f"{_DATA_PREFIX}{table}.json", json.dumps(table_rows, ensure_ascii=False).encode())
        written = 0
        for arcname, path, size in blobs:
            tar.add(str(path), arcname=arcname)
            written += size
            if progress:
                progress(written, manifest.blob_bytes)
    return manifest


def import_account_bundle(
    db: Session, *, account_id: int, src: BinaryIO, passphrase: str, secret_key: str, blob_root: Path,
    dry_run: bool = False, only: set[str] | None = None, new_names: dict[int, str] | None = None,
) -> AccountImportReport:
    """把按账号的包加进这个账号。永不覆盖：文库作为新文库、设置按名字合并。`dry_run` 全做一遍再回滚。
    成功（非预览）时**会 commit**。"""
    reader, tar = _open_tar(src, passphrase)
    manifest = _first_manifest(tar)
    if manifest.kind != "account":
        raise MigrationError("这是整实例迁移包，要用命令行导入（python -m app.migrate import）")
    rows: dict[str, list[dict]] = {}
    added = present = 0
    try:
        for member in tar:
            if member.name == "manifest.json":
                continue
            if member.name.startswith(_DATA_PREFIX) and member.isreg() and member.name.endswith(".json"):
                try:
                    rows[member.name[len(_DATA_PREFIX):-5]] = json.loads(tar.extractfile(member).read())
                except ValueError as exc:
                    raise MigrationError("迁移包里的数据看不懂，可能已损坏") from exc
            elif member.name.startswith("blobs/sha256/") and member.isreg():
                digest = member.name.rsplit("/", 1)[-1]
                if dry_run or (only is not None and not {"files", "library"} <= only):
                    present += 1                      # 预览不写文件，只数
                elif _store_blob(tar.extractfile(member), blob_root, digest):
                    added += 1
                else:
                    present += 1
            else:
                raise MigrationError(f"迁移包里有不认识的内容：{member.name!r}")
        while reader.read(1 << 20):                   # 读到结尾：确认最后一块、没有多余数据
            pass
    except SealedStreamError as exc:
        raise MigrationError(f"迁移包校验失败：{exc}") from exc
    except tarfile.TarError as exc:
        raise MigrationError("迁移包内容损坏") from exc

    known = {spec.table for spec in selected_specs(set(TIERS))}
    unknown = set(rows) - known
    if unknown:
        raise MigrationError(f"迁移包里有当前程序不认识的数据表：{sorted(unknown)}")
    parts = describe_parts(rows)
    libraries = _library_choices(db, account_id, rows, manifest.created_at)
    if only is not None:
        rows = choose_parts(rows, only)
    portable_key = manifest.portable_key
    try:
        reports = import_rows(
            db, account_id, rows, new_names=new_names,
            unwrap=lambda cipher: encrypt(decrypt(cipher, key=portable_key), key=secret_key))
        if dry_run:
            db.rollback()
        else:
            db.commit()
    except Exception:
        db.rollback()
        raise
    return AccountImportReport(manifest, dry_run, reports, added, present, parts, libraries)


def _library_choices(db: Session, account_id: int, rows: dict, created_at: str) -> list[dict]:
    """重名时建议用「原名（备份 月-日）」：一眼看出是哪天的数据。"""
    taken = existing_library_names(db, account_id)
    choices = []
    for library in rows.get("libraries", ()):
        name = library.get("name") or "文献库"
        exists = name in taken
        suggested = unique_name(f"{name}（备份 {created_at[5:10]}）" if exists else name, taken)
        works = sum(1 for w in rows.get("works", ()) if w.get("library_id") == library.get("id"))
        choices.append({"id": library.get("id"), "name": name, "works": works, "exists": exists,
                        "suggested": suggested})
    return choices


def read_account_manifest(src: BinaryIO, passphrase: str) -> Manifest:
    _reader, tar = _open_tar(src, passphrase)
    return _first_manifest(tar)


__all__ = ["AccountImportReport", "export_account_bundle", "import_account_bundle", "read_account_manifest"]
