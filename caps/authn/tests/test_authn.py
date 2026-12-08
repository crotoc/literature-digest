"""caps/authn 单测。不建库、不联网。

密码用的 argon2 参数刻意调到最低（`FAST`），否则每次 hash 要 64 MiB + 3 轮，
几十条测试会把跑测时间拖到分钟级。生产参数由调用方传 DEFAULT_PASSWORD_PARAMS。
"""

import time

import pytest

from caps.authn import (
    LOOKUP_PREFIX_CHARS,
    MalformedHash,
    PasswordParams,
    TokenExpired,
    TokenInvalid,
    check_password,
    hash_password,
    hash_token,
    new_token,
    sign,
    unsign,
    verify_token,
)

FAST = PasswordParams(time_cost=1, memory_cost=8, parallelism=1)
SECRET = "unit-test-secret-not-a-real-key"


# ── 密码 ───────────────────────────────────────────────────────────────────

class TestPasswordHashing:

    def test_correct_password_accepted(self):
        stored = hash_password("correct horse", params=FAST)
        assert check_password(stored, "correct horse", params=FAST).ok is True

    def test_wrong_password_rejected_without_raising(self):
        stored = hash_password("correct horse", params=FAST)
        assert check_password(stored, "wrong horse", params=FAST).ok is False


class TestNeedsRehash:

    def test_weaker_old_hash_wants_rehash(self):
        """用弱参数存的旧哈希，在目标参数变强后应当被标记为该升级。"""
        stored = hash_password("pw", params=FAST)
        stronger = PasswordParams(time_cost=2, memory_cost=16, parallelism=1)
        result = check_password(stored, "pw", params=stronger)
        assert result.ok is True
        assert result.needs_rehash is True


class TestMalformedHash:
    @pytest.mark.parametrize(
        "bad",
        [
            "$argon2id$truncated",
            # 非 ASCII 的坏数据：argon2-cffi 在编码阶段就炸，必须在本模块
            # 收成 MalformedHash，否则一行坏数据会变成一个 500
            "库里存的是明文",
        ],
    )
    def test_raises_not_returns_false(self, bad):
        """坏数据不能伪装成'密码不对'——那会让一次数据事故再也没人发现。"""
        with pytest.raises(MalformedHash):
            check_password(bad, "pw", params=FAST)


# ── 签名 ───────────────────────────────────────────────────────────────────

class TestSigning:
    def test_round_trip(self):
        token = sign("session-abc", secret=SECRET)
        assert unsign(token, secret=SECRET, max_age_seconds=60) == "session-abc"

    def test_tampered_payload_rejected(self):
        # payload 现在是 base64，不能靠替换原文来改它（那会变成空操作、
        # 让这条测试什么都测不到）。翻 payload 段的第一个字节，签名段原样留着。
        token = sign("session-abc", secret=SECRET)
        head, rest = token.split(".", 1)
        flipped = ("A" if head[0] != "A" else "B") + head[1:]
        assert flipped != head
        with pytest.raises(TokenInvalid):
            unsign(f"{flipped}.{rest}", secret=SECRET, max_age_seconds=60)

    def test_tampered_signature_rejected(self):
        token = sign("session-abc", secret=SECRET)
        body, _, sig = token.rpartition(".")
        forged = ("A" if sig[0] != "A" else "B") + sig[1:]
        with pytest.raises(TokenInvalid):
            unsign(f"{body}.{forged}", secret=SECRET, max_age_seconds=60)

    def test_wrong_secret_rejected(self):
        token = sign("x", secret=SECRET)
        with pytest.raises(TokenInvalid):
            unsign(token, secret="another-secret", max_age_seconds=60)

    def test_empty_secret_rejected(self):
        with pytest.raises(ValueError):
            sign("x", secret="")
        with pytest.raises(ValueError):
            sign("x", secret=[])
        with pytest.raises(ValueError):
            sign("x", secret=["ok", ""])


class TestExpiry:
    def test_expired_raises_token_expired(self):
        # itsdangerous 的时间戳是秒粒度、判定是 age > max_age，所以必须睡过
        # 两个整秒边界才稳定过期；睡 1.1 秒算出来的 age 可能还是 1，会 flaky。
        token = sign("x", secret=SECRET)
        time.sleep(2.1)
        with pytest.raises(TokenExpired):
            unsign(token, secret=SECRET, max_age_seconds=1)


class TestPurposeNamespace:
    def test_cross_purpose_token_rejected(self):
        """会话 cookie 拿去当密码重置令牌必须被拒。"""
        token = sign("abc", secret=SECRET, purpose="session")
        with pytest.raises(TokenInvalid):
            unsign(token, secret=SECRET, max_age_seconds=60, purpose="password_reset")


class TestKeyRotation:

    def test_all_keys_verify(self):
        old_token = sign("x", secret="old")
        assert unsign(old_token, secret=["old", "new"], max_age_seconds=60) == "x"

    def test_dropped_key_no_longer_verifies(self):
        old_token = sign("x", secret="old")
        with pytest.raises(TokenInvalid):
            unsign(old_token, secret=["new"], max_age_seconds=60)


# ── 随机令牌 ───────────────────────────────────────────────────────────────

class TestNewToken:
    def test_fields_consistent(self):
        token = new_token(prefix="ld")
        assert token.plaintext.startswith("ld_")
        assert token.lookup_prefix == token.plaintext[:LOOKUP_PREFIX_CHARS]
        assert token.hashed == hash_token(token.plaintext)

    def test_wrong_token_rejected(self):
        a, b = new_token(prefix="ld"), new_token(prefix="ld")
        assert verify_token(a.plaintext, b.hashed) is False

    def test_entropy_floor_enforced(self):
        with pytest.raises(ValueError):
            new_token(nbytes=8)

    def test_repr_hides_plaintext(self):
        """明文绝不该进日志或 traceback。"""
        token = new_token(prefix="ld")
        text = repr(token)
        assert token.plaintext not in text
        assert "已隐藏" in text
        assert token.lookup_prefix in text


class TestTokenHashing:

    def test_verify_against_garbage_is_false_not_error(self):
        assert verify_token("ld_abc", "") is False
        assert verify_token("ld_abc", "nope") is False
