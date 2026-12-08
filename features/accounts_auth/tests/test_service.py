import time

import pytest

from caps.authn import TokenInvalid
from domain.accounts import (
    InvalidCredentials,
    PasswordResetExpired,
    PasswordResetUsed,
    SessionRevoked,
    UsernameTaken,
)
from features.accounts_auth.service import (
    consume_password_reset,
    login,
    logout,
    register,
    request_password_reset,
    resume_session,
)

SECRET = "unit-test-secret-key"
PASSWORD = "correct horse battery"  # 19 字符，满足 >=12


def _register(db, username="alice", email="alice@example.org", password=PASSWORD):
    return register(db, username=username, email=email, password=password, allow_self_signup=True)


# ── register ───────────────────────────────────────────────────────────────


def test_register_creates_account_and_personal_library(db):
    result = _register(db)
    assert result.account.username == "alice"
    assert result.library.name == "alice 的文库"


def test_register_duplicate_username_raises(db):
    _register(db, username="alice", email="a1@example.org")
    with pytest.raises(UsernameTaken):
        _register(db, username="alice", email="a2@example.org")


# ── login ──────────────────────────────────────────────────────────────────


def test_login_returns_account_session_and_signed_cookie(db):
    _register(db)
    result = login(db, username_or_email="alice", password=PASSWORD, session_secret=SECRET)
    assert result.account.username == "alice"
    assert result.session.account_id == result.account.id
    assert isinstance(result.cookie_token, str) and result.cookie_token


def test_login_wrong_password_raises_invalid_credentials(db):
    _register(db)
    with pytest.raises(InvalidCredentials):
        login(db, username_or_email="alice", password="wrong password here", session_secret=SECRET)


# ── resume_session ───────────────────────────────────────────────────────────


def test_resume_session_recovers_account_from_cookie(db):
    _register(db)
    result = login(db, username_or_email="alice", password=PASSWORD, session_secret=SECRET)
    account = resume_session(
        db, cookie_token=result.cookie_token, session_secret=SECRET, max_age_seconds=3600
    )
    assert account.id == result.account.id


def test_resume_session_rejects_wrong_secret(db):
    _register(db)
    result = login(db, username_or_email="alice", password=PASSWORD, session_secret=SECRET)
    with pytest.raises(TokenInvalid):
        resume_session(
            db, cookie_token=result.cookie_token, session_secret="a-different-secret", max_age_seconds=3600
        )


def test_resume_session_rejects_revoked_session(db):
    _register(db)
    result = login(db, username_or_email="alice", password=PASSWORD, session_secret=SECRET)
    logout(db, session_id=result.session.id)
    with pytest.raises(SessionRevoked):
        resume_session(
            db, cookie_token=result.cookie_token, session_secret=SECRET, max_age_seconds=3600
        )


# ── password reset ─────────────────────────────────────────────────────────


def test_consume_password_reset_changes_password_and_login_works(db):
    _register(db)
    _account, plaintext = request_password_reset(db, email="alice@example.org", smtp_configured=True)
    consume_password_reset(db, plaintext=plaintext, new_password="a brand new password")

    with pytest.raises(InvalidCredentials):
        login(db, username_or_email="alice", password=PASSWORD, session_secret=SECRET)

    result = login(
        db, username_or_email="alice", password="a brand new password", session_secret=SECRET
    )
    assert result.account.username == "alice"


def test_consume_password_reset_used_twice_raises(db):
    _register(db)
    _account, plaintext = request_password_reset(db, email="alice@example.org", smtp_configured=True)
    consume_password_reset(db, plaintext=plaintext, new_password="a brand new password")
    with pytest.raises(PasswordResetUsed):
        consume_password_reset(db, plaintext=plaintext, new_password="yet another password")


def test_consume_password_reset_expired_raises(db):
    _register(db)
    _account, plaintext = request_password_reset(
        db, email="alice@example.org", smtp_configured=True, ttl_seconds=1
    )
    time.sleep(1.1)
    with pytest.raises(PasswordResetExpired):
        consume_password_reset(db, plaintext=plaintext, new_password="a brand new password")
