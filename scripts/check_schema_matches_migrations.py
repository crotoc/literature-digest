"""核对 `alembic upgrade head` 和模型的 `create_all` 建出来的库结构一致。

两条路通向同一个 schema：测试和全新的库文件走 create_all，生产走迁移。它们一旦
漂移，测试跑在一套 schema 上、线上是另一套，而且**不会有任何报错**。加完迁移
跑一下这个脚本（它自己建两个临时库再删）：

    .venv/bin/python scripts/check_schema_matches_migrations.py

**按结构比，不比 CREATE TABLE 的文本**：两者的 UNIQUE / FOREIGN KEY 子句书写
顺序不同（alembic 把约束排在 FK 后面），文本比会报 11 处假差异。
"""
import os
import subprocess
import sys

from sqlalchemy import create_engine, inspect

A = "/tmp/schema_create_all.sqlite3"
B = "/tmp/schema_alembic.sqlite3"
for f in (A, B):
    if os.path.exists(f):
        os.remove(f)

subprocess.run([".venv/bin/python", "-c",
                "import sys; from app.main import create_app; create_app(); "
                "from infra.db import new_file_session_factory; new_file_session_factory(sys.argv[1])", A],
               check=True, capture_output=True)
subprocess.run([".venv/bin/python", "-m", "alembic", "upgrade", "head"],
               check=True, env=dict(os.environ, DATABASE_URL=f"sqlite:///{B}"), capture_output=True)


def snapshot(path):
    insp = inspect(create_engine(f"sqlite:///{path}"))
    out = {}
    for table in insp.get_table_names():
        if table == "alembic_version":
            continue
        out[table] = {
            "columns": sorted(
                (c["name"], str(c["type"]), bool(c["nullable"])) for c in insp.get_columns(table)
            ),
            "pk": sorted(insp.get_pk_constraint(table)["constrained_columns"]),
            "unique": sorted(
                (tuple(sorted(u["column_names"])), u["name"]) for u in insp.get_unique_constraints(table)
            ),
            "fks": sorted(
                (tuple(sorted(f["constrained_columns"])), f["referred_table"]) for f in insp.get_foreign_keys(table)
            ),
            "indexes": sorted(
                (tuple(sorted(i["column_names"])), bool(i["unique"])) for i in insp.get_indexes(table)
            ),
        }
    return out


a, b = snapshot(A), snapshot(B)
bad = False
for name in sorted(set(a) | set(b)):
    if name not in a:
        print(f"!! 只有 alembic 建了表 {name}"); bad = True; continue
    if name not in b:
        print(f"!! 只有 create_all 建了表 {name}"); bad = True; continue
    for key in a[name]:
        if a[name][key] != b[name][key]:
            print(f"!! {name}.{key} 不同\n  create_all: {a[name][key]}\n  alembic   : {b[name][key]}")
            bad = True

print(f"\n{len(a)} 张表 / {sum(len(t['columns']) for t in a.values())} 个列")
print("两边结构不一致" if bad else "两边结构完全一致 ✅")
sys.exit(1 if bad else 0)
