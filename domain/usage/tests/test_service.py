from domain.usage.service import get_usage, increment_usage, list_usage, reset_usage

ACCOUNT = 1
OTHER_ACCOUNT = 2


# ── get_usage / increment_usage ───────────────────────────────────────────


def test_increment_usage_accumulates(db):
    increment_usage(db, account_id=ACCOUNT, period="2026-10", kind="ai_tokens", amount=500)
    increment_usage(db, account_id=ACCOUNT, period="2026-10", kind="ai_tokens", amount=300)
    assert get_usage(db, account_id=ACCOUNT, period="2026-10", kind="ai_tokens") == 800


def test_usage_scoped_per_account(db):
    increment_usage(db, account_id=ACCOUNT, period="2026-10", kind="ai_tokens", amount=500)
    assert get_usage(db, account_id=OTHER_ACCOUNT, period="2026-10", kind="ai_tokens") == 0


# ── list_usage ────────────────────────────────────────────────────────────


def test_list_usage_scoped_to_account(db):
    increment_usage(db, account_id=ACCOUNT, period="2026-10", kind="ai_tokens", amount=500)
    increment_usage(db, account_id=OTHER_ACCOUNT, period="2026-10", kind="ai_tokens", amount=99)

    rows = list_usage(db, account_id=ACCOUNT)
    assert len(rows) == 1
    assert rows[0].count == 500


# ── reset_usage ───────────────────────────────────────────────────────────


def test_reset_usage_then_increment_starts_fresh(db):
    increment_usage(db, account_id=ACCOUNT, period="2026-10", kind="ai_tokens", amount=500)
    reset_usage(db, account_id=ACCOUNT, period="2026-10", kind="ai_tokens")
    increment_usage(db, account_id=ACCOUNT, period="2026-10", kind="ai_tokens", amount=10)
    assert get_usage(db, account_id=ACCOUNT, period="2026-10", kind="ai_tokens") == 10
