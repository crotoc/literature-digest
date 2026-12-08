"""数据库结构版本，以及迁移脚本在分库布局下要用的几个小工具。

分库后同一个迁移脚本会在**每个库**上各跑一次（控制库、每个账号库、每个文库库），而每个库只有
自己那部分表。写迁移时：

    from infra import schema

    def upgrade() -> None:
        if schema.here("works"):                       # 这张表不在当前库就跳过
            with schema.batch("works") as batch_op:    # 改/删字段一律用它（SQLite 要重建表）
                batch_op.drop_column("old")
        if schema.here("new_table"):                   # 新表：先在 infra/tenancy 登记
            op.create_table("new_table", ..., **schema.table_options())

单库布局下 `here()` 恒为真，脚本两种布局通用。升级命令：`python -m app.migrate upgrade`。
跨库搬数据（表从一类库挪到另一类库）这里做不了，要单独写工具。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from alembic import op
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text

from infra.config import REPO_ROOT
from infra.tenancy import LIBRARY, PARTITIONS

#: 分库功能上线时的版本：没有版本记录的租户库都是这个结构。**永远不要改它。**
BASELINE = "d0e1f2a3b4c5"
DEFAULT_SCRIPTS = REPO_ROOT / "migrations"


def alembic_config(scripts: Path | None = None) -> Config:
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(scripts or DEFAULT_SCRIPTS))
    return config


@lru_cache(maxsize=1)
def head_revision() -> str:
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def read_revision(connection) -> str | None:
    if not inspect(connection).has_table("alembic_version"):
        return None
    return connection.execute(text("SELECT version_num FROM alembic_version")).scalar()


def stamp(connection, revision: str) -> None:
    connection.execute(text(
        "CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL, "
        "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"))
    connection.execute(text(
        "INSERT INTO alembic_version (version_num) SELECT :revision "
        "WHERE NOT EXISTS (SELECT 1 FROM alembic_version)"), {"revision": revision})


# ── 下面只在迁移脚本里用 ─────────────────────────────────────────────


def _kind() -> str | None:
    return op.get_context().opts.get("tenant_kind")


def here(table: str) -> bool:
    """这张表归不归当前正在升级的库管。"""
    kind = _kind()
    if kind is None:
        return True
    if table in PARTITIONS:
        return PARTITIONS[table] == kind
    return inspect(op.get_bind()).has_table(table)          # 已经从登记里删掉、等着 drop 的旧表


def table_options() -> dict:
    """`op.create_table` 的附加参数：文库库的自增编号按段分配，建表时要带上。"""
    return {"sqlite_autoincrement": True} if _kind() == LIBRARY else {}


def batch(table: str, **kwargs):
    """`op.batch_alter_table`，重建表时保住文库库的自增设置（直接用 op 的会悄悄丢掉）。"""
    if _kind() == LIBRARY:
        existing = op.get_bind().execute(
            text("SELECT sql FROM sqlite_master WHERE type='table' AND name=:name"), {"name": table}).scalar()
        if existing and "AUTOINCREMENT" in existing.upper():
            kwargs.setdefault("table_kwargs", {})["sqlite_autoincrement"] = True
    return op.batch_alter_table(table, **kwargs)


__all__ = ["BASELINE", "alembic_config", "batch", "head_revision", "here", "read_revision", "stamp", "table_options"]
