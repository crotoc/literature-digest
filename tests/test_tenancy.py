"""分区表的守卫：每张表都登记了分区；分库测试模式真的把表分开了。"""

import pytest
from sqlalchemy import select

from app.shell import registry
from infra import db as infra_db
from infra.tenancy import ACCOUNT, CONTROL, KINDS, LIBRARY, PARTITIONS, partition_of, tables_in, unclassified

registry.discover()


def test_every_table_in_the_metadata_has_a_partition_and_no_stale_entries():
    names = set(infra_db.Base.metadata.tables)
    assert unclassified(names) == [], "新表要在 infra/tenancy.PARTITIONS 里登记它属于哪类库"
    assert sorted(set(PARTITIONS) - names - {"_tx_probe"}) == [], "PARTITIONS 里有已经不存在的表"
    assert set(PARTITIONS.values()) <= set(KINDS)


def test_the_key_tables_are_where_the_design_says():
    assert partition_of("accounts") == CONTROL and partition_of("library_members") == CONTROL
    assert partition_of("connections") == ACCOUNT and partition_of("jobs") == ACCOUNT
    assert partition_of("works") == LIBRARY and partition_of("chat_messages") == LIBRARY
    with pytest.raises(KeyError):
        partition_of("no_such_table")


def test_split_memory_engines_hold_only_their_own_tables():
    engines = infra_db._split_memory_engines()
    for kind in KINDS:
        have = set()
        with engines[kind].connect() as conn:
            have = {r[0] for r in conn.exec_driver_sql(
                "select name from sqlite_master where type='table' and name not like 'sqlite_%'")}
        expected = {t.name for t in tables_in(kind, infra_db.Base.metadata)}
        assert expected <= have and not (have & {t.name for k in KINDS if k != kind
                                                 for t in tables_in(k, infra_db.Base.metadata)}), kind


def test_a_partitioned_session_routes_by_table_and_cross_partition_sql_fails_loudly():
    from sqlalchemy.exc import OperationalError
    accounts, works = infra_db.Base.metadata.tables["accounts"], infra_db.Base.metadata.tables["works"]
    session = infra_db._partitioned_sessionmaker(infra_db._split_memory_engines())()
    assert session.execute(select(accounts)).all() == [] and session.execute(select(works)).all() == []
    with pytest.raises(OperationalError):                 # 一条语句跨了两类库
        session.execute(select(accounts).join(works, accounts.c.id == works.c.library_id))
