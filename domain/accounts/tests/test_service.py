from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from caps.authn import PasswordParams
from domain.accounts.models import Account, PasswordReset
from domain.accounts.service import (
    EmailTaken,
    InvalidCredentials,
    PasswordResetExpired,
    PasswordResetUsed,
    SessionRevoked,
    TokenNotFound,
    TokenRevoked,
    UsernameTaken,
    consume_password_reset,
    create_account,
    create_api_token,
    create_session,
    get_session,
    request_password_reset,
    revoke_api_token,
    revoke_session,
    verify_api_token,
    verify_password,
)

_WEAK_PARAMS = PasswordParams(time_cost=1, memory_cost=8, parallelism=1)


def _utcnow() -> datetime:
    """和 service.py 存的朴素 UTC 时间保持同一种形状，否则测试里直接写
    带时区的 datetime 去比较/赋值会在跟 DB 读出来的朴素时间比较时报
    aware/naive 混用的 TypeError。"""
    return datetime.now(UTC).replace(tzinfo=None)


def _make_account(db, *, username="alice", email="alice@example.com", password="correct horse"):
    return create_account(db, username=username, email=email, password=password)


# ── create_account / get_account ──────────────────────────────────────────


def test_create_account_duplicate_username_raises(db):
    _make_account(db)
    with pytest.raises(UsernameTaken):
        create_account(db, username="alice", email="other@example.com", password="x" * 12)


def test_create_account_duplicate_email_case_insensitive_raises(db):
    _make_account(db, email="alice@example.com")
    with pytest.raises(EmailTaken):
        create_account(db, username="other", email="ALICE@EXAMPLE.COM", password="x" * 12)


# ── verify_password ───────────────────────────────────────────────────────


def test_verify_password_by_email_ok(db):
    _make_account(db, email="alice@example.com", password="correct horse")
    account = verify_password(db, username_or_email="ALICE@example.com", password="correct horse")
    assert account.username == "alice"


def test_verify_password_wrong_password_raises(db):
    _make_account(db, password="correct horse")
    with pytest.raises(InvalidCredentials):
        verify_password(db, username_or_email="alice", password="wrong")


def test_verify_password_upgrades_weak_hash(db):
    account = create_account(db, username="alice", email="a@example.com", password="correct horse",
                              password_params=_WEAK_PARAMS)
    old_hash = db.get(Account, account.id).password_hash

    verify_password(db, username_or_email="alice", password="correct horse")

    new_hash = db.get(Account, account.id).password_hash
    assert new_hash != old_hash


# ── 会话 ─────────────────────────────────────────────────────────────────


def test_get_session_revoked_raises(db):
    account = _make_account(db)
    session = create_session(db, account.id)
    revoke_session(db, session.id)
    with pytest.raises(SessionRevoked):
        get_session(db, session.id)


# ── API token ──────────────────────────────────────────────────────────────


def test_verify_api_token_ok_updates_last_used_at(db):
    account = _make_account(db)
    token, plaintext = create_api_token(db, account.id)
    assert token.last_used_at is None

    verified = verify_api_token(db, plaintext)
    assert verified.id == token.id
    assert verified.last_used_at is not None


def test_verify_api_token_revoked_raises(db):
    account = _make_account(db)
    token, plaintext = create_api_token(db, account.id)
    revoke_api_token(db, token.id, account_id=account.id)
    with pytest.raises(TokenRevoked):
        verify_api_token(db, plaintext)


def test_verify_api_token_tampered_suffix_raises(db):
    account = _make_account(db)
    _token, plaintext = create_api_token(db, account.id)
    tampered = plaintext[:-1] + ("x" if plaintext[-1] != "x" else "y")
    with pytest.raises(InvalidCredentials):
        verify_api_token(db, tampered)


def test_revoke_api_token_wrong_account_raises_not_found(db):
    account = _make_account(db)
    other = create_account(db, username="mallory", email="mallory@example.com", password="x" * 12)
    token, _plaintext = create_api_token(db, account.id)
    with pytest.raises(TokenNotFound):
        revoke_api_token(db, token.id, account_id=other.id)


# ── 密码重置 ───────────────────────────────────────────────────────────────


def test_request_password_reset_unknown_email_returns_none(db):
    assert request_password_reset(db, email="nobody@example.com") is None


def test_consume_password_reset_changes_password(db):
    account = _make_account(db, password="old password")
    old_hash = db.get(Account, account.id).password_hash
    _account, plaintext = request_password_reset(db, email="alice@example.com")

    updated = consume_password_reset(db, plaintext=plaintext, new_password="new password")

    assert updated.id == account.id
    new_hash = db.get(Account, account.id).password_hash
    assert new_hash != old_hash
    verify_password(db, username_or_email="alice", password="new password")


def test_consume_password_reset_used_twice_raises(db):
    _make_account(db)
    _account, plaintext = request_password_reset(db, email="alice@example.com")
    consume_password_reset(db, plaintext=plaintext, new_password="x" * 12)
    with pytest.raises(PasswordResetUsed):
        consume_password_reset(db, plaintext=plaintext, new_password="y" * 12)


def test_consume_password_reset_expired_raises(db):
    _make_account(db)
    _account, plaintext = request_password_reset(db, email="alice@example.com")

    row = db.scalar(select(PasswordReset))
    row.expires_at = _utcnow() - timedelta(seconds=1)
    db.flush()

    with pytest.raises(PasswordResetExpired):
        consume_password_reset(db, plaintext=plaintext, new_password="x" * 12)
