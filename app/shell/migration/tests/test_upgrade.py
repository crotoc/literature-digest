"""分库结构升级。

`baseline_tenants/*.sql` 是分库上线那一刻（`schema.BASELINE`）三类库的真实结构，**永远不要重新生成**：
它代表用户手里已经存在的旧库。第一个测试拿它升到最新再和代码里的模型对比——改了模型没写迁移、
或迁移没处理好分库，这里就会红。
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from app.shell import registry
from app.shell.migration.upgrade import UpgradeError, upgrade_tenants
from infra import db as infra_db
from infra import schema

BASELINE_SQL = Path(__file__).parent / "baseline_tenants"
LIB = 7
TENANTS = (("control", None, "control.sqlite3"), ("account", 3, "accounts/3.sqlite3"),
           ("library", LIB, f"libraries/{LIB}.sqlite3"))


@pytest.fixture()
def old_root(tmp_path):
    """一套停在 BASELINE、还没有版本记录的分库。"""
    registry.discover()
    root = tmp_path / "data"
    for kind, _key, name in TENANTS:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path)
        connection.executescript((BASELINE_SQL / f"{kind}.sql").read_text())
        connection.commit()
        connection.close()
    return root


def _query(path: Path, sql: str, *params):
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(sql, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def _columns(path: Path) -> dict:
    tables = [r[0] for r in _query(path, "select name from sqlite_master where type='table'")]
    return {t: sorted((c[1], c[2], c[3]) for c in _query(path, f'pragma table_info("{t}")'))
            for t in tables if not t.startswith(("sqlite_", "pdf_chunks_fts", "alembic_"))}


def test_old_databases_upgraded_to_head_match_the_models(old_root, tmp_path):
    upgrade_tenants(old_root)
    fresh = tmp_path / "fresh"
    for kind, key, name in TENANTS:
        infra_db.create_tenant_database(fresh, kind, key)
        assert _columns(old_root / name) == _columns(fresh / name), f"{kind} 库升级后和模型对不上"
        assert _query(old_root / name, "select version_num from alembic_version") == [(schema.head_revision(),)]


def test_a_database_from_another_version_is_refused(tmp_path):
    registry.discover()
    path = infra_db.create_tenant_database(tmp_path, "account", 3)
    _query(path, "update alembic_version set version_num='0123456789ab'")
    with pytest.raises(infra_db.TenantSchemaOutdated, match="app.migrate upgrade"):
        infra_db.create_tenant_database(tmp_path, "account", 3)
    with pytest.raises(UpgradeError, match="不认识"):
        upgrade_tenants(tmp_path)


# ── 用一套临时的迁移脚本演练真实的结构变更 ─────────────────────────────

def _scripts(tmp_path: Path, body: str) -> Path:
    scripts = tmp_path / "scripts"
    (scripts / "versions").mkdir(parents=True)
    for name in ("env.py", "script.py.mako"):
        shutil.copy(schema.DEFAULT_SCRIPTS / name, scripts / name)
    head = ("from alembic import op\nimport sqlalchemy as sa\nfrom infra import schema\n"
            "branch_labels = depends_on = None\n")
    (scripts / "versions" / "a.py").write_text(
        f'{head}revision = "{schema.BASELINE}"\ndown_revision = None\ndef upgrade():\n    pass\n')
    (scripts / "versions" / "b.py").write_text(
        f'{head}revision = "ffff00000001"\ndown_revision = "{schema.BASELINE}"\ndef upgrade():\n{body}')
    return scripts


CHANGE = '''
    if schema.here("works"):
        op.add_column("works", sa.Column("shout", sa.Text()))
        op.execute("UPDATE works SET shout = upper(title)")            # 迁数据
        with schema.batch("tags", recreate="always") as batch_op:       # 改字段（重建表）
            batch_op.alter_column("name", new_column_name="label")
    if schema.here("jobs"):
        with schema.batch("jobs") as batch_op:                         # 删字段
            batch_op.drop_column("reason")
    if schema.here("brand_new"):                                       # 没登记也不存在：任何库都不建
        op.create_table("brand_new", sa.Column("id", sa.Integer(), primary_key=True))
'''


def _has_columns(path, table, column) -> bool:
    return any(c[1] == column for c in _query(path, f"pragma table_info({table})"))


def _insert_minimal(path: Path, table: str, **values) -> None:
    """按表结构补齐所有非空列，只关心给定的那几个值。"""
    for _cid, name, kind, notnull, default, pk in _query(path, f"pragma table_info({table})"):
        if name not in values and notnull and default is None and not pk:
            values[name] = 0 if "INT" in kind or "BOOL" in kind else "2026-01-01 00:00:00"
    names = ", ".join(values)
    _query(path, f"insert into {table} ({names}) values ({', '.join('?' * len(values))})", *values.values())


def test_add_alter_drop_and_move_data_across_every_database(old_root, tmp_path):
    library, account = old_root / f"libraries/{LIB}.sqlite3", old_root / "accounts/3.sqlite3"
    _insert_minimal(library, "works", id=LIB * infra_db.ID_SPAN + 1, library_id=LIB, title="abc")
    # 空表也得保住编号段
    _query(library, "insert into sqlite_sequence (name, seq) values ('tags', ?)", LIB * infra_db.ID_SPAN + 40)

    report = upgrade_tenants(old_root, scripts=_scripts(tmp_path, CHANGE))

    assert sorted(report.upgraded) == ["accounts/3.sqlite3", "control.sqlite3", f"libraries/{LIB}.sqlite3"]
    assert _query(library, "select shout from works") == [("ABC",)]
    assert _has_columns(library, "tags", "label") and not _has_columns(library, "tags", "name")
    assert not _has_columns(account, "jobs", "reason")
    assert "AUTOINCREMENT" in _query(library, "select sql from sqlite_master where name='tags'")[0][0].upper()
    assert _query(library, "select seq from sqlite_sequence where name='tags'") == [(LIB * infra_db.ID_SPAN + 40,)]
    assert (report.backup / "accounts/3.sqlite3").is_file()
    assert upgrade_tenants(old_root, scripts=tmp_path / "scripts").upgraded == []      # 再跑一次什么都不做


@pytest.mark.parametrize("body, message", [
    ('''
    if schema.here("jobs"):
        op.add_column("jobs", sa.Column("extra", sa.Text()))
    if schema.here("works"):
        raise RuntimeError("故意失败")
''', "故意失败"),
    ('''
    if schema.here("jobs"):
        op.add_column("jobs", sa.Column("extra", sa.Text()))
    if schema.here("tags"):
        with op.batch_alter_table("tags", recreate="always"):      # 绕过 schema.batch
            pass
''', "丢了自增编号"),
])
def test_any_failure_puts_every_database_back(old_root, tmp_path, body, message):
    before = {name: _columns(old_root / name) for _k, _i, name in TENANTS}
    with pytest.raises(UpgradeError, match=message):
        upgrade_tenants(old_root, scripts=_scripts(tmp_path, body))
    for _kind, _key, name in TENANTS:
        assert _columns(old_root / name) == before[name]
        assert _query(old_root / name, "select version_num from alembic_version") == [(schema.BASELINE,)]
