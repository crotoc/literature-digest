"""单库 → 分库：行数对得上、id 不变、各归各家、残留行如实报告、拆完能用。"""

from __future__ import annotations

import sqlite3

import pytest

import domain.traces  # noqa: F401  载入模型，源库里才会建这张表
from app.shell.migration.split import SplitError, split_database
from domain.accounts import create_account
from domain.libraries import create_library
from domain.settings import set_account_setting
from domain.works import add_identifier, create_work, list_works
from infra import db as infra_db


@pytest.fixture()
def source(tmp_path):
    path = tmp_path / "single.sqlite3"
    factory = infra_db.new_file_session_factory(str(path))
    with factory() as db:
        for name in ("amy", "bob"):
            account = create_account(db, username=name, email=f"{name}@x.org", password="correct-horse-battery")
            library = create_library(db, owner_account_id=account.id, name=f"{name} 的库")
            work = create_work(db, library_id=library.id, title=f"{name} 的文献")
            add_identifier(db, library_id=library.id, work_id=work.id, scheme="doi", value=f"10.1/{name}")
            set_account_setting(db, account_id=account.id, module="m", key="k", value=name)
        db.commit()
    return path


def test_split_keeps_every_row_in_the_right_place(source, tmp_path):
    out = tmp_path / "split"
    report = split_database(source, out)
    assert report.accounts == [1, 2] and report.libraries == [1, 2] and report.orphans == {}
    assert report.tables["works"] == (2, 2) and report.tables["settings_account"] == (2, 2)

    engines = infra_db.TenantEngines(infra_db._open_tenant_file(out))
    with infra_db._routed_sessionmaker(engines)() as db:
        infra_db.bind_library(db, 2)
        [work] = list_works(db, library_id=2)
        assert (work.id, work.title) == (2, "bob 的文献")                      # id 原样保留
        new = create_work(db, library_id=2, title="拆分之后新加的")
        assert new.id > 2 * infra_db.ID_SPAN                                   # 新行用这个库自己的号段
        db.commit()
    engines.dispose()


def test_rows_whose_parent_is_gone_are_reported_not_silently_lost(source, tmp_path):
    with sqlite3.connect(source) as raw:
        raw.execute("INSERT INTO trace_steps (trace_id, step_type, observation, created_at) "
                    "VALUES (999, 'x', '{}', '2026-01-01')")
    report = split_database(source, tmp_path / "split")
    assert report.orphans == {"trace_steps": 1}


def test_refuses_to_write_over_existing_data(source, tmp_path):
    out = tmp_path / "split"
    out.mkdir()
    (out / "control.sqlite3").write_bytes(b"x")
    with pytest.raises(SplitError):
        split_database(source, out)
