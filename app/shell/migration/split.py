"""把现有的单个数据库拆成 控制库 + 账号库 + 文库库。

只读打开源库，写进一个**空目录**；所有行的 id 原样保留。拆完逐表核对：
`源行数 == 分出去的行数 + 找不到归属的行数`。找不到归属的（父行早被删掉的残留）如实报告。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from infra.db import Base, create_tenant_database
from infra.tenancy import ACCOUNT, CONTROL, LIBRARY, PARTITIONS

#: 没有直接归属列的表：沿哪一列找到哪张父表（父表自己再按它的规则找）
_VIA = {
    "intent_versions": ("intent_id", "intents"),
    "intent_destinations": ("intent_id", "intents"),
    "intent_seen": ("intent_id", "intents"),
    "discovery_runs": ("intent_id", "intents"),
    "candidates": ("intent_id", "intents"),
    "trace_steps": ("trace_id", "traces"),
    "pdf_chunks": ("work_id", "works"),
    "work_provenance": ("work_id", "works"),
    "chat_threads": ("work_id", "works"),
    "chat_messages": ("thread_id", "chat_threads"),
    "tag_group_members": ("tag_id", "tags"),
}
_OWNER_COLUMN = {ACCOUNT: "account_id", LIBRARY: "library_id"}


class SplitError(Exception):
    """拆分做不下去，消息给人看。"""


@dataclass
class SplitReport:
    accounts: list[int] = field(default_factory=list)
    libraries: list[int] = field(default_factory=list)
    #: 下划线开头的临时/调试表，不搬
    ignored: list[str] = field(default_factory=list)
    #: 表 → (源行数, 分出去几行)
    tables: dict[str, tuple[int, int]] = field(default_factory=dict)

    @property
    def orphans(self) -> dict[str, int]:
        return {name: total - copied for name, (total, copied) in self.tables.items() if total > copied}


def _owner_condition(table: str, kind: str, source: str = "src") -> str:
    """`table` 里属于某个账号/文库的行的 WHERE 条件（`?` 是账号或文库 id）。"""
    if table in _VIA:
        column, parent = _VIA[table]
        return f'"{column}" IN (SELECT id FROM {source}."{parent}" WHERE {_owner_condition(parent, kind, source)})'
    return f'"{_OWNER_COLUMN[kind]}" = ?'


def _columns(connection: sqlite3.Connection, schema: str, table: str) -> list[str]:
    return [row[1] for row in connection.execute(f'PRAGMA {schema}.table_info("{table}")')]


def _copy(target: Path, source: Path, kind: str, key: int | None, report: SplitReport) -> None:
    connection = sqlite3.connect(target.as_uri(), uri=True)
    try:
        connection.execute("ATTACH DATABASE ? AS src", (f"{source.as_uri()}?mode=ro",))
        present = {r[0] for r in connection.execute("SELECT name FROM src.sqlite_master WHERE type='table'")}
        for name in sorted(n for n, k in PARTITIONS.items() if k == kind):
            if name not in Base.metadata.tables or name not in present:
                continue
            wanted = _columns(connection, "main", name)
            have = set(_columns(connection, "src", name))
            missing = [c for c in wanted if c not in have]
            if missing:
                raise SplitError(f"源库的 {name} 缺列 {missing}——先把源库升级到最新版本再拆")
            columns = ", ".join(f'"{c}"' for c in wanted)
            where, params = ("", ()) if kind == CONTROL else (f" WHERE {_owner_condition(name, kind)}", (key,))
            cursor = connection.execute(
                f'INSERT INTO main."{name}" ({columns}) SELECT {columns} FROM src."{name}"{where}', params)
            total, copied = report.tables.get(name, (0, 0))
            total = connection.execute(f'SELECT count(*) FROM src."{name}"').fetchone()[0]
            report.tables[name] = (total, copied + cursor.rowcount)
        connection.commit()
    finally:
        connection.close()


def _check_every_table_is_handled(reader: sqlite3.Connection) -> list[str]:
    """源库里任何一张有数据的表没被处理都不许开始——悄悄漏掉一张表比拆分失败糟得多。"""
    unhandled, ignored = [], []
    for (name,) in reader.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        if name == "alembic_version" or name.startswith(("sqlite_", "pdf_chunks_fts")):
            continue                                  # 版本号、内部表、由触发器重建的全文索引
        if name in PARTITIONS and name in Base.metadata.tables:
            continue
        if name.startswith("_"):
            ignored.append(name)
            continue
        if reader.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]:
            unhandled.append(name)
    if unhandled:
        raise SplitError(f"这些表不知道该拆去哪，先在 infra/tenancy 里登记：{sorted(unhandled)}")
    return sorted(ignored)


def split_database(source: Path, out: Path) -> SplitReport:
    """把 `source`（单库 SQLite 文件）拆进 `out`（必须不存在或是空目录）。"""
    source, out = source.resolve(), out.resolve()
    if not source.is_file():
        raise SplitError(f"源库不存在：{source}")
    if out.exists() and any(out.iterdir()):
        raise SplitError(f"目标目录不是空的：{out}（不会覆盖已有数据）")
    out.mkdir(parents=True, exist_ok=True)

    reader = sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)
    try:
        report = SplitReport(
            ignored=_check_every_table_is_handled(reader),
            accounts=[r[0] for r in reader.execute("SELECT id FROM accounts ORDER BY id")],
            libraries=[r[0] for r in reader.execute("SELECT id FROM libraries ORDER BY id")],
        )
    finally:
        reader.close()

    _copy(create_tenant_database(out, CONTROL, None), source, CONTROL, None, report)
    for account_id in report.accounts:
        _copy(create_tenant_database(out, ACCOUNT, account_id), source, ACCOUNT, account_id, report)
    for library_id in report.libraries:
        _copy(create_tenant_database(out, LIBRARY, library_id), source, LIBRARY, library_id, report)
    return report


__all__ = ["SplitError", "SplitReport", "split_database"]
