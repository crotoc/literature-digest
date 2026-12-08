from datetime import datetime

import pytest

from caps.schedule import InvalidCronExpression
from domain.schedules import (
    list_due_schedules,
    list_schedules,
    mark_run,
    upsert_schedule,
)

ACCOUNT = 1
OTHER_ACCOUNT = 2

# 0=周一（APScheduler from_crontab 的编号，见 caps/schedule/README.md）
WEEKLY_MONDAY = "0 3 * * 0"
DAILY = "0 3 * * *"


def test_upsert_is_idempotent_on_target(db):
    first = upsert_schedule(
        db, account_id=ACCOUNT, target_kind="intent_discovery", target_id=7, cron=WEEKLY_MONDAY
    )
    second = upsert_schedule(
        db, account_id=ACCOUNT, target_kind="intent_discovery", target_id=7, cron=DAILY, enabled=False
    )
    assert second.id == first.id
    assert second.cron == DAILY
    assert second.enabled is False
    assert len(list_schedules(db, account_id=ACCOUNT)) == 1


def test_upsert_invalid_cron_raises(db):
    with pytest.raises(InvalidCronExpression):
        upsert_schedule(db, account_id=ACCOUNT, target_kind="intent_discovery", target_id=7, cron="garbage")


def test_list_schedules_scoped_to_account(db):
    upsert_schedule(db, account_id=ACCOUNT, target_kind="intent_discovery", target_id=7, cron=DAILY)
    upsert_schedule(db, account_id=OTHER_ACCOUNT, target_kind="intent_discovery", target_id=8, cron=DAILY)
    assert [s.target_id for s in list_schedules(db, account_id=ACCOUNT)] == [7]


def test_list_due_schedules_never_run_is_due(db):
    upsert_schedule(db, account_id=ACCOUNT, target_kind="intent_discovery", target_id=7, cron=DAILY)
    due = list_due_schedules(db, as_of=datetime(2026, 10, 10, 12, 0, 0))
    assert [s.target_id for s in due] == [7]


def test_list_due_schedules_excludes_disabled(db):
    upsert_schedule(
        db, account_id=ACCOUNT, target_kind="intent_discovery", target_id=7, cron=DAILY, enabled=False
    )
    due = list_due_schedules(db, as_of=datetime(2026, 10, 10, 12, 0, 0))
    assert due == []


def test_list_due_schedules_excludes_not_yet_due(db):
    upsert_schedule(db, account_id=ACCOUNT, target_kind="intent_discovery", target_id=7, cron=DAILY)
    mark_run(db, target_kind="intent_discovery", target_id=7, when=datetime(2026, 10, 10, 3, 0, 0))
    due = list_due_schedules(db, as_of=datetime(2026, 10, 10, 12, 0, 0))  # 还没到第二天 3am
    assert due == []


def test_list_due_schedules_includes_past_due(db):
    upsert_schedule(db, account_id=ACCOUNT, target_kind="intent_discovery", target_id=7, cron=DAILY)
    mark_run(db, target_kind="intent_discovery", target_id=7, when=datetime(2026, 10, 10, 3, 0, 0))
    due = list_due_schedules(db, as_of=datetime(2026, 10, 12, 0, 0, 0))
    assert [s.target_id for s in due] == [7]
