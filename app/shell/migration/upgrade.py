"""分库布局的结构升级：对控制库、每个账号库、每个文库库逐个跑 alembic 迁移。

要么全部升到最新，要么一个都不变：动手前给每个要升的库做快照（`pre-upgrade-<时间>/`），任何一个
失败就把已经改过的全部还原。**必须先停掉 web / worker / bot。**
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from alembic import command
from alembic.script import ScriptDirectory

from infra import schema
from infra.db import ID_SPAN, numbered_tables, raw_tenant_engine
from infra.tenancy import ACCOUNT, CONTROL, LIBRARY


class UpgradeError(Exception):
    """升级没做成，消息给人看。"""


@dataclass
class UpgradeReport:
    total: int = 0
    upgraded: list[str] = field(default_factory=list)
    revision: str = ""
    backup: Path | None = None


def _tenant_files(data_root: Path) -> list[tuple[str, int | None, Path]]:
    files: list[tuple[str, int | None, Path]] = []
    if (data_root / "control.sqlite3").is_file():
        files.append((CONTROL, None, data_root / "control.sqlite3"))
    for kind, folder in ((ACCOUNT, "accounts"), (LIBRARY, "libraries")):
        found = [p for p in (data_root / folder).glob("*.sqlite3") if p.stem.isdigit()]
        files += [(kind, int(p.stem), p) for p in sorted(found, key=lambda p: int(p.stem))]
    return files


def _revision_of(path: Path) -> str:
    engine = raw_tenant_engine(path)
    try:
        with engine.begin() as connection:
            revision = schema.read_revision(connection)
            if revision is None:
                schema.stamp(connection, schema.BASELINE)
        return revision or schema.BASELINE
    finally:
        engine.dispose()


def _copy_database(source: Path, target: Path) -> None:
    """SQLite 在线备份：带上 WAL 里的内容，也能原样写回正在用 WAL 的库。"""
    reader, writer = sqlite3.connect(source), sqlite3.connect(target)
    try:
        reader.backup(writer)
    finally:
        reader.close()
        writer.close()


def _sequences(path: Path) -> dict[str, int]:
    connection = sqlite3.connect(path)
    try:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
            return {}
        return dict(connection.execute("SELECT name, seq FROM sqlite_sequence").fetchall())
    finally:
        connection.close()


def _keep_library_numbering(path: Path, library_id: int, before: dict[str, int]) -> None:
    """重建过的表必须还带自增，编号接着原来的走；否则新行会用回旧号、和别的文库撞号。"""
    connection = sqlite3.connect(path)
    try:
        for table in (t.name for t in numbered_tables(LIBRARY)):
            row = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if row is None:
                continue
            if "AUTOINCREMENT" not in row[0].upper():
                raise UpgradeError(f"迁移重建或新建了 {table} 但丢了自增编号：用 infra.schema.batch / table_options")
            highest = connection.execute(f'SELECT coalesce(max(id), 0) FROM "{table}"').fetchone()[0]
            wanted = max(library_id * ID_SPAN, highest, before.get(table, 0))
            updated = connection.execute(
                "UPDATE sqlite_sequence SET seq = max(seq, ?) WHERE name = ?", (wanted, table))
            if not updated.rowcount:
                connection.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, wanted))
        connection.commit()
    finally:
        connection.close()


def upgrade_tenants(data_root: Path, *, scripts: Path | None = None) -> UpgradeReport:
    config = schema.alembic_config(scripts)
    script = ScriptDirectory.from_config(config)
    head = script.get_current_head()
    known = {revision.revision for revision in script.walk_revisions()}
    files = _tenant_files(data_root)
    report = UpgradeReport(total=len(files), revision=head)

    pending = []
    for kind, key, path in files:
        revision = _revision_of(path)
        if revision not in known:
            raise UpgradeError(f"{path} 的版本 {revision} 这个程序不认识（数据来自更新的版本？），没有改动任何库")
        if revision != head:
            pending.append((kind, key, path))
    if not pending:
        return report

    report.backup = data_root / f"pre-upgrade-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S-%f')}"
    snapshots = []
    for _kind, _key, path in pending:
        snapshot = report.backup / path.relative_to(data_root)
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        _copy_database(path, snapshot)
        snapshots.append((path, snapshot))

    current = None
    try:
        for kind, key, path in pending:
            current = path
            before = _sequences(path)
            engine = raw_tenant_engine(path)
            try:
                with engine.connect() as connection:
                    config.attributes.update(connection=connection, tenant_kind=kind)
                    command.upgrade(config, "head")
                    connection.commit()
            finally:
                engine.dispose()
            if kind == LIBRARY:
                _keep_library_numbering(path, key, before)
            report.upgraded.append(str(path.relative_to(data_root)))
    except BaseException as exc:
        for path, snapshot in snapshots:
            _copy_database(snapshot, path)
        raise UpgradeError(f"升级 {current} 失败，所有库已还原到升级前：{exc}") from exc
    return report


__all__ = ["UpgradeError", "UpgradeReport", "upgrade_tenants"]
