"""caps/secrets 单测。不建库、不联网、不读 .env。"""

import time

import pytest

from caps.secrets import (
    MASK_WIDTH,
    DecryptFailed,
    InvalidKey,
    decrypt,
    derive_key,
    encrypt,
    generate_key,
    looks_encrypted,
    mask,
    rotate,
)

KEY = generate_key()
OTHER_KEY = generate_key()
PLAIN = "sk-proj-abcdef1234567890"


class TestKeys:

    def test_derive_differs_by_purpose(self):
        """同一口令派生出的不同用途密钥必须互不相通。"""
        a = derive_key("a-long-enough-passphrase", salt="deploy-salt", purpose="connections")
        b = derive_key("a-long-enough-passphrase", salt="deploy-salt", purpose="sessions")
        assert a != b
        token = encrypt(PLAIN, key=a)
        with pytest.raises(DecryptFailed):
            decrypt(token, key=b)

    def test_short_passphrase_rejected(self):
        with pytest.raises(InvalidKey):
            derive_key("tooshort", salt="deploy-salt", purpose="x")

    @pytest.mark.parametrize("bad", ["", "not-base64!!", "c2hvcnQ="])
    def test_malformed_key_rejected(self, bad):
        with pytest.raises(InvalidKey):
            encrypt(PLAIN, key=bad)


class TestRoundTrip:
    def test_round_trip(self):
        assert decrypt(encrypt(PLAIN, key=KEY), key=KEY) == PLAIN

    def test_unicode_plaintext(self):
        plain = "密钥🎉Müller\n多行"
        assert decrypt(encrypt(plain, key=KEY), key=KEY) == plain


class TestDecryptFailures:
    def test_wrong_key(self):
        with pytest.raises(DecryptFailed):
            decrypt(encrypt(PLAIN, key=KEY), key=OTHER_KEY)

    def test_tampered_ciphertext(self):
        token = encrypt(PLAIN, key=KEY)
        flipped = token[:20] + ("A" if token[20] != "A" else "B") + token[21:]
        with pytest.raises(DecryptFailed):
            decrypt(flipped, key=KEY)

    def test_plaintext_never_in_exception_message(self):
        """异常消息会进日志，绝不能带明文或密钥。"""
        try:
            decrypt(encrypt(PLAIN, key=KEY), key=OTHER_KEY)
        except DecryptFailed as error:
            text = f"{error}{error.args}"
            assert PLAIN not in text
            assert KEY not in text
            assert OTHER_KEY not in text


class TestMaxAge:

    def test_expired_token_rejected(self):
        # Fernet 时间戳是秒粒度，睡过两个整秒边界才稳定过期
        token = encrypt(PLAIN, key=KEY)
        time.sleep(2.1)
        with pytest.raises(DecryptFailed):
            decrypt(token, key=KEY, max_age_seconds=1)


class TestKeyRotation:
    def test_last_key_encrypts(self):
        """本项目约定：列表里最后一个是当前密钥（和 authn 一致，
        与 cryptography 原生 MultiFernet 的顺序相反，本模块内部反转）。"""
        token = encrypt(PLAIN, key=[OTHER_KEY, KEY])
        assert decrypt(token, key=KEY) == PLAIN

    def test_old_key_still_decrypts(self):
        old_token = encrypt(PLAIN, key=OTHER_KEY)
        assert decrypt(old_token, key=[OTHER_KEY, KEY]) == PLAIN

    def test_rotated_token_survives_dropping_old_key(self):
        """刷完一遍就能把老密钥从列表里删掉——这是 rotate 存在的理由。"""
        old_token = encrypt(PLAIN, key=OTHER_KEY)
        fresh = rotate(old_token, key=[OTHER_KEY, KEY])
        assert decrypt(fresh, key=[KEY]) == PLAIN


class TestLooksEncrypted:

    def test_plaintext_not_recognized(self):
        for plain in ["sk-proj-abc", "", "hello", "123456"]:
            assert looks_encrypted(plain) is False


class TestMask:
    def test_shape(self):
        result = mask("sk-proj-abcdef1234")
        assert result.display == "•" * MASK_WIDTH + "1234"
        assert result.last == "1234"

    def test_short_value_fully_masked(self):
        """长度 <= keep 时一个字符都不能露。"""
        for short in ["a", "ab", "abc", "abcd"]:
            result = mask(short, keep=4)
            assert result.last == ""
            assert short not in result.display

    def test_bullet_count_fixed_regardless_of_length(self):
        """圆点数量不反映真实长度——长度本身也是信息。"""
        short = mask("abcde12345")
        long = mask("x" * 500 + "12345"[:4] + "1234")
        assert short.display.count("•") == long.display.count("•") == MASK_WIDTH
