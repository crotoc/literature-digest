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


# ── 真路由：每个账号、每个文库各自一个库 ───────────────────────────────────────


def _routed():
    return infra_db.new_routed_memory_factory()


def test_each_account_and_library_gets_its_own_database():
    from domain.libraries import create_library
    from domain.settings import get_account_setting, set_account_setting
    from domain.works import create_work, list_works
    factory = _routed()
    with factory() as db:
        first, second = create_library(db, owner_account_id=1, name="甲"), create_library(db, owner_account_id=2, name="乙")
        db.commit()
    for account, library, title in ((1, first, "A 的文献"), (2, second, "B 的文献")):
        with factory() as db:
            infra_db.bind_account(db, account)
            infra_db.bind_library(db, library.id)
            create_work(db, library_id=library.id, title=title)
            set_account_setting(db, account_id=account, module="m", key="k", value=title)
            db.commit()
    with factory() as db:
        infra_db.bind_account(db, 2)
        infra_db.bind_library(db, first.id)
        assert [w.title for w in list_works(db, library_id=first.id)] == ["A 的文献"]
        assert list_works(db, library_id=second.id) == []                      # B 的数据根本不在这个库里
        assert get_account_setting(db, account_id=1, module="m", key="k") is None
        assert get_account_setting(db, account_id=2, module="m", key="k") == "B 的文献"


def test_touching_tenant_tables_without_saying_whose_is_an_error():
    from domain.libraries import create_library, list_libraries_for_account
    from domain.works import list_works
    with _routed()() as db:
        library = create_library(db, owner_account_id=1, name="x")
        assert [x.id for x in list_libraries_for_account(db, 1)] == [library.id]   # 控制库不用指定
        with pytest.raises(infra_db.UnboundTenant):
            list_works(db, library_id=library.id)


def test_switching_library_inside_one_session_does_not_mix_up_identical_ids():
    from domain.works import create_work, get_work
    with _routed()() as db:
        infra_db.bind_library(db, 1)
        a = create_work(db, library_id=1, title="库一")
        infra_db.bind_library(db, 2)
        b = create_work(db, library_id=2, title="库二")
        assert (a.id, b.id) == (infra_db.ID_SPAN + 1, 2 * infra_db.ID_SPAN + 1)   # 各占一段号，不撞
        assert get_work(db, b.id).title == "库二"
        infra_db.bind_library(db, 1)
        assert get_work(db, a.id).title == "库一"


def test_binding_is_a_no_op_for_an_ordinary_single_database_session():
    session = infra_db.new_memory_session()
    infra_db.bind_account(session, 1)
    infra_db.bind_library(session, 2)
    assert "account_id" not in session.info
