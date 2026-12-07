"""分库布局下的账号单元：各干各的、只起有活的、受并发上限约束。"""

from __future__ import annotations

import pytest

from app.worker import units
from domain.accounts.models import Account
from domain.jobs import create_job, list_jobs
from infra import db as infra_db


@pytest.fixture()
def factory(monkeypatch):
    f = infra_db.new_routed_memory_factory()
    monkeypatch.setattr(infra_db, "SessionFactory", f)
    with f() as session:
        for account_id in (1, 2, 3):
            session.add(Account(id=account_id, username=f"u{account_id}", email=f"u{account_id}@x.org",
                                password_hash="x"))
        session.commit()
    return f


def _queue(factory, account_id):
    with factory() as session:
        infra_db.bind_account(session, account_id)
        create_job(session, account_id=account_id, kind="metadata_lookup_batch", payload={})
        session.commit()


def test_only_accounts_with_work_get_a_unit_and_see_only_their_own_jobs(factory):
    assert units.accounts_to_run() == []
    _queue(factory, 2)
    assert units.accounts_to_run() == [2]
    with factory() as session:
        infra_db.bind_account(session, 1)
        assert list_jobs(session, account_id=2) == []          # 别人的任务根本不在这个库里
    assert units.accounts_to_run(everyone=True) == [1, 2, 3]


class _Fake:
    def __init__(self):
        self.alive = True

    def is_alive(self):
        return self.alive


def test_one_unit_per_account_and_a_global_limit():
    spawned: dict[int, _Fake] = {}
    pool = units.Units(start=lambda a: spawned.setdefault(a, _Fake()), limit=2)
    assert pool.launch([1, 2, 3]) == [1, 2]
    assert pool.launch([1, 3]) == []                            # 1 还在跑，3 没名额
    spawned[1].alive = False
    assert pool.launch([3]) == [3]
